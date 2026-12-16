"""
HIU = Health Information User: this hospital *receiving* a patient's records from other hospitals.

The steps, in order:
  1. create_consent_request() -> a doctor asks to see a patient's records (the patient must agree)
  2. accept_artefact()        -> the patient agreed: check the consent ("artefact") ABDM sends us
  3. request_data()           -> ask the other hospital for the records and decrypt what arrives
  4. seal() / unseal()        -> received records are stored encrypted in our database
  5. describe(), timeline(),
     lab_trends()             -> turn the FHIR records into simple lists for the screen
  6. enforce_retention()      -> delete received records when the consent says so
"""
import base64
import hashlib
import json
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import hip
from app.config import settings
from app.database import SessionLocal
from app.models import Doctor, HiuConsentArtefact, HiuConsentRequest, HiuDataRequest, Patient, RetrievedRecord, User, utcnow
from app.routers.fhir import prechecks, validate
from app.services import audit

# Why a hospital may ask for records (ABDM purpose codes)
PURPOSES = {
    "CAREMGT": "Care Management",
    "BTG": "Break the Glass",
    "PUBHLTH": "Public Health",
    "HPAYMT": "Healthcare Payment",
    "DSRCH": "Disease Specific Healthcare Research",
    "PATRQT": "Self Requested",
}

# The record categories that can be requested, e.g. "OPConsultation", "Prescription"
HI_TYPES = list(hip.HI_TYPES.values())

# Our record type -> label, e.g. "OPConsultRecord" -> "OP consultation"
CATEGORIES = {}
for _record_type, _hi_type in hip.HI_TYPES.items():
    CATEGORIES[_record_type] = hip.HI_LABELS[_hi_type]


class HiuError(Exception):
    """A problem the user should see (the router turns it into a 422 error)."""
    pass


class SealingKeyMissing(RuntimeError):
    """A record was sealed with a key that is no longer configured."""
    pass


# ---------------------------------------------------------------------------
# 4. Sealing: received records are stored encrypted with AES-GCM
#
# New format:  "v2.<key id>.<base64 of nonce + ciphertext>"   (key from RECORD_SEALING_KEY)
# Old format:  "<base64 of nonce + ciphertext>"                (key derived from JWT_SECRET)
# ---------------------------------------------------------------------------

def _derive(secret: str, salt: bytes, info: bytes) -> bytes:
    """Turn a text secret into a 32-byte AES key."""
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(secret.encode())


def _sealing_key(secret: str) -> tuple[str, bytes]:
    """(short key id, AES key) for a sealing secret. The id tells which key sealed a record."""
    key = _derive(secret, b"abdm-hospital-record-sealing", b"v2")
    key_id = hashlib.sha256(key).hexdigest()[:12]
    return key_id, key


def active_key_id() -> str | None:
    if not settings.record_sealing_key:
        return None
    key_id, _key = _sealing_key(settings.record_sealing_key)
    return key_id


def _legacy_key() -> bytes:
    return _derive(settings.jwt_secret, b"abdm-hospital-hiu-storage", b"v1")


def _encrypt(key: bytes, text: str) -> str:
    nonce = os.urandom(12)
    ciphertext = AESGCM(key).encrypt(nonce, text.encode(), None)
    return base64.b64encode(nonce + ciphertext).decode()


def seal(text: str) -> str:
    """Encrypt a received record before it is stored."""
    if not settings.record_sealing_key:
        return _encrypt(_legacy_key(), text)
    key_id, key = _sealing_key(settings.record_sealing_key)
    return f"v2.{key_id}.{_encrypt(key, text)}"


def unseal(sealed: str) -> str:
    """Decrypt a stored record."""
    if sealed.startswith("v2."):
        _version, key_id, body = sealed.split(".", 2)
        # The current key and any old keys (after a key change)
        keys = {}
        for secret in [settings.record_sealing_key, *settings.record_sealing_old_key_list]:
            if secret:
                found_id, found_key = _sealing_key(secret)
                keys[found_id] = found_key
        if key_id not in keys:
            raise SealingKeyMissing(f"Sealed with key {key_id}, which is not configured")
        key = keys[key_id]
    else:
        key = _legacy_key()
        body = sealed

    raw = base64.b64decode(body)
    nonce = raw[:12]
    ciphertext = raw[12:]
    return AESGCM(key).decrypt(nonce, ciphertext, None).decode()


def needs_reseal(sealed: str) -> bool:
    """True if the record is not sealed with the current key (scripts/reseal_records.py fixes that)."""
    key_id = active_key_id()
    return key_id is not None and not sealed.startswith(f"v2.{key_id}.")


def bundle_json(record: RetrievedRecord) -> dict:
    """The FHIR bundle of a received record."""
    return json.loads(unseal(record.content))


# ---------------------------------------------------------------------------
# 5. Reading FHIR bundles for the screen
# ---------------------------------------------------------------------------

def _text(concept: dict | None) -> str | None:
    """The readable name of a FHIR CodeableConcept: its "text", else the first coding's "display"."""
    concept = concept or {}
    if concept.get("text"):
        return concept["text"]
    for coding in concept.get("coding", []):
        if coding.get("display"):
            return coding["display"]
    return None


def _code(concept: dict | None, system: str) -> str | None:
    """The code of a CodeableConcept from a given code system (the system URL ends with `system`)."""
    concept = concept or {}
    for coding in concept.get("coding", []):
        if coding.get("system", "").endswith(system):
            return coding.get("code")
    return None


def _time(value: str | None) -> datetime:
    """A date text as datetime, for sorting (unknown dates sort first)."""
    try:
        return hip.parse_time(value) or datetime.min
    except ValueError:
        return datetime.min


def _first(items: list | None) -> dict:
    """The first element of a list, or {} when there is none."""
    if items:
        return items[0]
    return {}


def _narrative(resource: dict) -> str:
    """The readable text of a FHIR section, without HTML tags."""
    html = (resource.get("text") or {}).get("div", "")
    without_tags = re.sub(r"<[^>]+>", " ", html)
    return " ".join(without_tags.split())


def _describe_observation(o: dict, default_date) -> dict:
    quantity = o.get("valueQuantity") or {}
    reference_range = _first(o.get("referenceRange"))

    # "13.0 – 17.0", or the range's text, or None
    range_text = reference_range.get("text")
    if not range_text:
        limits = [str(reference_range[k]["value"]) for k in ("low", "high") if k in reference_range]
        range_text = " – ".join(limits) or None

    components = []
    for component in o.get("component", []):
        component_quantity = component.get("valueQuantity") or {}
        components.append({"name": _text(component.get("code")),
                           "value": component_quantity.get("value"),
                           "unit": component_quantity.get("unit")})

    return {
        "name": _text(o.get("code")),
        "loinc": _code(o.get("code"), "loinc.org"),
        "value": quantity.get("value"),
        "category": _code(_first(o.get("category")), "observation-category"),
        "value_text": o.get("valueString"),
        "unit": quantity.get("unit") or quantity.get("code"),
        "date": o.get("effectiveDateTime") or default_date,
        "reference_range": range_text,
        "interpretation": _code(_first(o.get("interpretation")), "v3-ObservationInterpretation"),
        "components": components or None,
    }


def describe(bundle: dict) -> dict:
    """The main facts of a FHIR document bundle: type, date, source, diagnoses, medicines, results ..."""
    resources = [entry.get("resource", {}) for entry in bundle.get("entry", [])]

    def of(kind: str) -> list[dict]:
        """All resources of one type, e.g. of("Condition")."""
        return [r for r in resources if r.get("resourceType") == kind]

    compositions = of("Composition")
    composition = compositions[0] if compositions else {}
    profile_url = _first((composition.get("meta") or {}).get("profile")) or ""
    profile = profile_url.rsplit("/", 1)[-1] if profile_url else ""
    kind = profile if profile in CATEGORIES else None
    when = composition.get("date")

    source = None
    for organization in of("Organization"):
        source = organization.get("name")
        break

    return {
        "record_type": kind,
        "category": CATEGORIES.get(kind, "Other record"),
        "date": when,
        "title": composition.get("title"),
        "source": source,
        "authors": [a.get("display") for a in composition.get("author", []) if a.get("display")],
        "conditions": [{"text": _text(c.get("code")),
                        "icd10": _code(c.get("code"), "icd-10"),
                        "status": _code(c.get("clinicalStatus"), "condition-clinical")} for c in of("Condition")],
        "medications": [{"name": _text(m.get("medicationCodeableConcept")),
                         "status": m.get("status"),
                         "dosage": _first(m.get("dosageInstruction")).get("text")} for m in of("MedicationRequest")],
        "observations": [_describe_observation(o, when) for o in of("Observation")],
        "reports": [{"name": _text(d.get("code")), "conclusion": d.get("conclusion")} for d in of("DiagnosticReport")],
        "immunizations": [{"vaccine": _text(i.get("vaccineCode")), "date": i.get("occurrenceDateTime")}
                          for i in of("Immunization")],
        "allergies": [_text(a.get("code")) for a in of("AllergyIntolerance")],
        "sections": [{"title": s.get("title"), "text": _narrative(s)}
                     for s in composition.get("section", []) if _narrative(s)],
    }


def timeline(records: list[tuple[int, dict]]) -> list[dict]:
    """One line per record, newest first. `records` is a list of (record id, describe() result)."""

    def first_names(items: list[dict], key: str, how_many: int) -> list[str]:
        names = [item[key] for item in items if item[key]]
        return names[:how_many]

    entries = []
    for record_id, facts in records:
        highlights = (first_names(facts["conditions"], "text", 3)
                      + first_names(facts["medications"], "name", 3)
                      + first_names(facts["reports"], "name", 2))
        entries.append({"record_id": record_id, "date": facts["date"], "category": facts["category"],
                        "source": facts["source"], "highlights": highlights})

    def by_date(entry):
        return _time(entry["date"])

    return sorted(entries, key=by_date, reverse=True)


def lab_trends(records: list[tuple[int, dict]]) -> list[dict]:
    """Lab tests that appear in more than one record, with their values over time."""
    # 1. Group the lab results by test (by LOINC code, or else by name)
    groups: dict[tuple, dict] = {}
    for record_id, facts in records:
        for o in facts["observations"]:
            if o["category"] != "laboratory" or not o["name"]:
                continue
            if o["loinc"]:
                key = ("loinc", o["loinc"])
            else:
                key = ("name", o["name"].strip().lower())
            if key not in groups:
                groups[key] = {"test": o["name"], "loinc": o["loinc"], "points": []}
            point = {"record_id": record_id}
            for field in ("date", "value", "value_text", "unit", "interpretation", "reference_range"):
                point[field] = o[field]
            groups[key]["points"].append(point)

    # 2. For tests measured more than once: sort by date and compute the change
    def by_date(point):
        return _time(point["date"])

    trends = []
    for group in groups.values():
        if len(group["points"]) <= 1:
            continue
        points = sorted(group["points"], key=by_date)
        same_unit = len({p["unit"] for p in points}) == 1
        all_numbers = all(isinstance(p["value"], (int, float)) for p in points)
        comparable = same_unit and all_numbers
        trends.append({
            **group,
            "points": points,
            "comparable": comparable,
            "change": round(points[-1]["value"] - points[0]["value"], 3) if comparable else None,
            "note": None if comparable else "Not compared: units differ or values are not numeric",
        })

    def by_test_name(trend):
        return trend["test"].lower()

    return sorted(trends, key=by_test_name)


# ---------------------------------------------------------------------------
# 1. Consent request
# ---------------------------------------------------------------------------

def create_consent_request(db: Session, user: User, patient: Patient, doctor: Doctor, purpose: str, hi_types: list[str],
                           date_from: datetime, date_to: datetime, erase_at: datetime, reason: str | None) -> HiuConsentRequest:
    if not (patient.abha_verified and patient.abha_address):
        raise HiuError("The patient's ABHA address must be verified with ABDM first (ABDM HIP page)")
    if purpose not in PURPOSES or not hi_types or not set(hi_types) <= set(HI_TYPES):
        raise HiuError("Choose a purpose of use and at least one supported record category")
    if not date_from <= date_to <= utcnow() + timedelta(days=1):
        raise HiuError("The date range must end today or earlier and start before it ends")
    if erase_at <= utcnow():
        raise HiuError("The data erase date must be in the future")
    if not doctor.is_active or doctor.hospital_id != patient.hospital_id:
        raise HiuError("Choose an active doctor of this hospital as the requester")

    request = HiuConsentRequest(
        hospital_id=patient.hospital_id,
        patient_id=patient.id,
        requested_by_id=user.id,
        requester_doctor_id=doctor.id,
        abha_address=patient.abha_address,
        purpose_code=purpose,
        hi_types=sorted(hi_types),
        date_from=date_from,
        date_to=date_to,
        data_erase_at=erase_at,
        reason=reason,
        request_id=str(uuid.uuid4()),
        consent_request_id=str(uuid.uuid4()),
        status="pending_consent",
        mode=hip.MODE,
        status_message="Waiting for the patient to grant or deny consent in their ABHA app",
    )
    db.add(request)
    audit(db, user, "hiu.consent_request", "patient", patient.id,
          {"purpose": purpose, "hi_types": hi_types, "requester": doctor.full_name})
    return request


# ---------------------------------------------------------------------------
# 2. Consent artefact
# ---------------------------------------------------------------------------

def _artefact_problem(request: HiuConsentRequest, detail: dict, start, end, erase_at) -> str | None:
    """Why the consent artefact does not match our request, or None when it is fine."""
    if detail["hiu"]["id"] != hip.hiu_id(request.hospital):
        return "it is for a different HIU"
    if detail["patient"]["id"].lower() != request.abha_address.lower():
        return "it is for a different patient"
    if not detail["hiTypes"] or not set(detail["hiTypes"]) <= set(request.hi_types):
        return "it covers types that were not requested"
    if detail["purpose"]["code"] != request.purpose_code:
        return "its purpose differs from the request"
    one_second = timedelta(seconds=1)
    if not (request.date_from - one_second <= start <= end <= request.date_to + one_second):
        return "its date range is wider than requested"
    if not erase_at > utcnow():
        return "it has already expired"
    if not detail["careContexts"]:
        return "it lists no care contexts"
    return None


def accept_artefact(db: Session, request: HiuConsentRequest, detail: dict, source: str) -> HiuConsentArtefact:
    """Store the consent for one provider hospital, marked "valid" or "invalid"."""
    permission = detail["permission"]
    start = hip.parse_time(permission["dateRange"]["from"])
    end = hip.parse_time(permission["dateRange"]["to"])
    erase_at = hip.parse_time(permission["dataEraseAt"])

    problem = _artefact_problem(request, detail, start, end, erase_at)
    if problem:
        status = "invalid"
        status_message = f"Artefact not accepted: {problem}"
    else:
        status = "valid"
        status_message = f"Valid consent from {source} for {', '.join(detail['hiTypes'])}"

    artefact = HiuConsentArtefact(
        consent_request=request,
        artefact_id=detail["consentId"],
        hip_id=detail["hip"]["id"],
        detail=detail,
        fetched_at=utcnow(),
        hi_types=detail["hiTypes"],
        care_contexts=detail["careContexts"],
        date_from=start,
        date_to=end,
        data_erase_at=erase_at,
        status=status,
        status_message=status_message,
    )
    db.add(artefact)
    return artefact


# ---------------------------------------------------------------------------
# 3. Get the data
# ---------------------------------------------------------------------------

def request_data(db: Session, artefact: HiuConsentArtefact, send) -> HiuDataRequest:
    """Ask the provider for the records of one consent and store what arrives.

    `send` is a function that takes our public key material and returns the provider's answer.
    """
    request = artefact.consent_request
    keys = hip.new_keys()

    data_request = HiuDataRequest(
        artefact_id=artefact.id,
        request_id=str(uuid.uuid4()),
        push_token=secrets.token_urlsafe(32),
        status="requested",
        expires_at=utcnow() + timedelta(hours=24),
        pages_expected=1,
    )
    db.add(data_request)
    db.flush()

    reply = send({"public": keys["public"], "nonce": keys["nonce"]})
    if reply.get("error"):
        data_request.status = "failed"
        data_request.status_message = f"The provider answered: {reply['error']}"
        return data_request

    material = reply["keyMaterial"]
    allowed_references = {context["careContextReference"] for context in artefact.care_contexts}
    stored = 0
    refused = 0

    for entry in reply["entries"]:
        # Decrypt and check each record; anything unexpected is refused
        try:
            if entry["careContextReference"] not in allowed_references:
                raise ValueError("care context not covered by the consent")
            content = hip.decrypt(entry["content"], keys, material["dhPublicKey"]["keyValue"], material["nonce"])
            bundle = json.loads(content)
            if bundle.get("resourceType") != "Bundle":
                raise ValueError("content is not a FHIR Bundle")
        except Exception:
            refused += 1
            continue

        facts = describe(bundle)
        stored += 1
        db.add(RetrievedRecord(
            hospital_id=request.hospital_id,
            patient_id=request.patient_id,
            data_request_id=data_request.id,
            consent_artefact_id=artefact.artefact_id,
            source_hip_id=artefact.hip_id,
            source_name=facts["source"],
            care_context_reference=entry["careContextReference"],
            record_type=facts["record_type"],
            category=facts["category"],
            record_date=hip.parse_time(facts["date"]),
            content=seal(content),                     # stored encrypted
            mode=hip.MODE,
            erase_at=artefact.data_erase_at,
            checksum_ok=hashlib.md5(content.encode()).hexdigest() == entry.get("checksum"),
            validation_issues=prechecks(bundle),
        ))

    data_request.status = "received"
    data_request.transaction_id = reply["transactionId"]
    data_request.pages_received = 1
    data_request.status_message = f"{stored} record(s) received and stored"
    if refused:
        data_request.status_message += f"; {refused} refused"

    audit(db, None, "hiu.data_received", "patient", request.patient_id, {"consent": artefact.artefact_id, "records": stored},
          hospital_id=request.hospital_id)
    return data_request


# ---------------------------------------------------------------------------
# 6. Retention and validation
# ---------------------------------------------------------------------------

def enforce_retention(db: Session) -> None:
    """Delete received records whose consent said they must be erased by now."""
    for row in db.scalars(select(RetrievedRecord).where(RetrievedRecord.erase_at <= utcnow())):
        db.delete(row)
    db.commit()


def validate_record(record_id: int) -> None:
    """Run the HL7 validator on a received record (in its own database session)."""
    with SessionLocal() as db:
        row = db.get(RetrievedRecord, record_id)
        if row:
            status, issues, _validator = validate(bundle_json(row))
            row.validation_status = status
            row.validation_issues = issues
            db.commit()
