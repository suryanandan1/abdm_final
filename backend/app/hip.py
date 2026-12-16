"""
HIP = Health Information Provider: this hospital *sharing* its records through ABDM (simulated).

The steps, in order:
  1. verify_abha()         -> ABDM confirms the patient's ABHA address (name, gender, year of birth match)
  2. sync_care_contexts()  -> every validated FHIR record of the patient becomes a "care context"
  3. link_care_contexts()  -> the care contexts are linked to the patient's ABHA address
  4. consent_notify()      -> ABDM tells us a patient granted (or revoked) consent for another hospital
  5. share()               -> we encrypt the consented records for that hospital

Encryption (as ABDM specifies): both sides make a key pair (X25519); from our private key and their public
key we get a shared secret, turn it into an AES key with HKDF, and encrypt with AES-GCM.
"""
import base64
import hashlib
import json
import secrets
import uuid
from datetime import datetime, timezone

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import demo
from app.config import settings
from app.models import CareContext, FhirRecord, HipConsent, HipPatientLink, Hospital, Patient, User, utcnow
from app.services import audit

MODE = "simulation"

# Our record type -> ABDM "health information type"
HI_TYPES = {
    "OPConsultRecord": "OPConsultation",
    "PrescriptionRecord": "Prescription",
    "DiagnosticReportRecord": "DiagnosticReport",
    "DischargeSummaryRecord": "DischargeSummary",
    "ImmunizationRecord": "ImmunizationRecord",
    "WellnessRecord": "WellnessRecord",
    "HealthDocumentRecord": "HealthDocumentRecord",
}

# ABDM health information type -> label for the screen
HI_LABELS = {
    "OPConsultation": "OP consultation",
    "Prescription": "Prescription",
    "DiagnosticReport": "Lab report",
    "DischargeSummary": "Discharge summary",
    "ImmunizationRecord": "Immunization",
    "WellnessRecord": "Wellness record",
    "HealthDocumentRecord": "Health document",
}

# The simulated ABDM registry of ABHA accounts: {abha_address: {"name": ..., "gender": ..., ...}}
registry: dict[str, dict] = demo.abha_accounts()


class HipError(Exception):
    """A problem the user should see (the router turns it into a 422 error)."""
    pass


def require_staff_consent_simulation() -> None:
    """Consent is the patient's decision: staff may only act as the patient when explicitly allowed (tests/demos)."""
    if not settings.allow_staff_consent_simulation:
        raise HTTPException(403, "Only the patient can give, deny or revoke consent. They do this after signing in "
                                 "with their ABHA address (Consent requests).")


# ---------------------------------------------------------------------------
# Encryption helpers
# ---------------------------------------------------------------------------

def b64(data: bytes) -> str:
    """bytes -> base64 text"""
    return base64.b64encode(data).decode()


def new_keys() -> dict:
    """A new key pair plus a random 32-byte nonce: {"private": ..., "public": "...", "nonce": "..."}"""
    private = X25519PrivateKey.generate()
    public = b64(private.public_key().public_bytes_raw())
    nonce = b64(secrets.token_bytes(32))
    return {"private": private, "public": public, "nonce": nonce}


def session_cipher(keys: dict, peer_public: str, peer_nonce: str) -> tuple[AESGCM, bytes]:
    """The AES-GCM cipher and IV both sides can compute from their own keys and the other side's public key."""
    # 1. Shared secret from our private key and their public key
    their_public_key = X25519PublicKey.from_public_bytes(base64.b64decode(peer_public))
    shared_secret = keys["private"].exchange(their_public_key)

    # 2. Combine both nonces (XOR byte by byte)
    our_nonce = base64.b64decode(keys["nonce"])
    their_nonce = base64.b64decode(peer_nonce)
    xor = bytes(a ^ b for a, b in zip(our_nonce, their_nonce))

    # 3. AES key from the secret (salt = first 20 bytes of the XOR); IV = last 12 bytes
    aes_key = HKDF(algorithm=hashes.SHA256(), length=32, salt=xor[:20], info=None).derive(shared_secret)
    iv = xor[-12:]
    return AESGCM(aes_key), iv


def encrypt(text: str, keys: dict, peer_public: str, peer_nonce: str) -> str:
    cipher, iv = session_cipher(keys, peer_public, peer_nonce)
    return b64(cipher.encrypt(iv, text.encode(), None))


def decrypt(data: str, keys: dict, peer_public: str, peer_nonce: str) -> str:
    cipher, iv = session_cipher(keys, peer_public, peer_nonce)
    return cipher.decrypt(iv, base64.b64decode(data), None).decode()


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def hip_id(hospital: Hospital) -> str:
    """The hospital's ABDM HIP ID (with fallbacks for the demo)."""
    return hospital.abdm_hip_id or settings.abdm_hip_id or "SIM_HIP_001"


def hiu_id(hospital: Hospital) -> str:
    """The hospital's ABDM HIU ID (with fallbacks for the demo)."""
    return hospital.abdm_hiu_id or settings.abdm_hiu_id or "SIM_HIU_LOCAL"


def hospital_names(db: Session, role: str) -> dict[str, str]:
    """{HIP ID or HIU ID: hospital name} for all hospitals. role is "hip" or "hiu"."""
    names = {}
    for hospital in db.scalars(select(Hospital).order_by(Hospital.id.desc())):
        if role == "hip":
            names[hip_id(hospital)] = hospital.name
        else:
            names[hiu_id(hospital)] = hospital.name
    return names


def parse_time(value: str | None) -> datetime | None:
    """'2026-01-05T10:00:00Z' -> datetime in UTC without time zone info (how the database stores times)."""
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


# ---------------------------------------------------------------------------
# 1-3. Verify the ABHA, create care contexts, link them
# ---------------------------------------------------------------------------

def sync_care_contexts(db: Session, patient: Patient) -> list[CareContext]:
    """Make a care context for every shareable FHIR record of the patient that does not have one yet."""
    existing = set()
    for context in db.scalars(select(CareContext).where(CareContext.patient_id == patient.id)):
        existing.add(context.fhir_record_id)

    hospital_code = db.get(Hospital, patient.hospital_id).code

    for record in db.scalars(select(FhirRecord).where(FhirRecord.patient_id == patient.id)):
        if record.id in existing or not record.hip_eligible:
            continue
        hi_type = HI_TYPES[record.record_type]
        record_date = parse_time(record.bundle["entry"][0]["resource"].get("date")) or record.generated_at
        reference = f"{hospital_code}-{record.source_type.upper().replace('_', '-')}-{record.source_id}"
        db.add(CareContext(
            hospital_id=patient.hospital_id,
            patient_id=patient.id,
            fhir_record_id=record.id,
            hi_type=hi_type,
            reference=reference,                                          # e.g. CGH-CONSULTATION-12
            display=f"{HI_LABELS[hi_type]} · {record_date:%d %b %Y}",     # e.g. OP consultation · 05 Jan 2026
            record_date=record_date,
        ))
    db.flush()

    query = select(CareContext).where(CareContext.patient_id == patient.id).order_by(CareContext.id)
    return db.scalars(query).all()


def verify_abha(db: Session, user: User, patient: Patient) -> HipPatientLink:
    """Ask (simulated) ABDM to confirm the patient's ABHA address. On success we get a link token."""
    if not patient.abha_address:
        raise HipError("Enter the patient's ABHA address first")
    if patient.gender not in ("M", "F", "O"):
        raise HipError("ABDM linking needs gender M, F or O")

    link = db.scalar(select(HipPatientLink).where(HipPatientLink.patient_id == patient.id))
    if link is None:
        link = HipPatientLink(hospital_id=patient.hospital_id, patient_id=patient.id)
    link.abha_address = patient.abha_address
    link.mode = MODE
    link.request_id = str(uuid.uuid4())
    link.link_token = None

    account = registry.get(patient.abha_address.lower())
    if account is None:
        link.status = "failed"
        link.message = f"ABDM could not verify {link.abha_address}: ABHA address not found"
    elif not _demographics_match(account, patient):
        link.status = "failed"
        link.message = f"ABDM could not verify {link.abha_address}: demographic details do not match the ABHA account"
    else:
        link.status = "verified"
        link.link_token = secrets.token_urlsafe(32)
        link.message = "ABHA address verified by ABDM (demographic match); link token received"

        abdm_number = account.get("abhaNumber")
        if patient.abha_number and abdm_number and patient.abha_number != abdm_number:
            link.message += "; the ABHA number on file differs from ABDM's and was not marked verified"
        else:
            patient.abha_number = patient.abha_number or abdm_number
            patient.abha_verified = True
            patient.abha_verified_at = utcnow()
            patient.abha_verification_method = "abdm_link_token"

    db.add(link)
    audit(db, user, "hip.link_token_request", "patient", patient.id)
    return link


def _demographics_match(account: dict, patient: Patient) -> bool:
    """Same name (ignoring capitals), gender and year of birth as the ABHA account."""
    return (account["name"].lower() == patient.full_name.lower()
            and account["gender"] == patient.gender
            and account["yearOfBirth"] == patient.year_of_birth)


def link_care_contexts(db: Session, user: User, patient: Patient, contexts: list[CareContext]) -> str:
    link = db.scalar(select(HipPatientLink).where(HipPatientLink.patient_id == patient.id))
    if link is None or link.status != "verified" or not link.link_token:
        raise HipError("Verify the patient's ABHA address with ABDM (link token) first")
    if not contexts:
        raise HipError("No care contexts to link")

    for context in contexts:
        context.link_status = "linked"
        context.linked_abha_address = link.abha_address
        context.linked_at = utcnow()
        context.link_method = "hip_initiated"
        context.message = "Linked by ABDM"

    references = [context.reference for context in contexts]
    audit(db, user, "hip.care_context_link", "patient", patient.id, {"care_contexts": references})
    return f"{len(contexts)} care context(s) linked to {link.abha_address}"


# ---------------------------------------------------------------------------
# 4. Consent from ABDM
# ---------------------------------------------------------------------------

def consent_problem(db: Session, hospital: Hospital, detail: dict) -> tuple[str | None, Patient | None]:
    """Check a consent sent by ABDM. Returns (problem or None, the patient)."""
    if detail["hip"]["id"] != hip_id(hospital):
        return "Consent is for a different HIP", None

    refs = detail.get("careContexts") or []
    abha_address = detail["patient"]["id"].lower()

    # Every listed care context must be ours ...
    wanted = [ref["careContextReference"] for ref in refs]
    query = select(CareContext).where(CareContext.hospital_id == hospital.id, CareContext.reference.in_(wanted))
    contexts = db.scalars(query).all()
    if not refs or len(contexts) != len(refs):
        return "Consent lists care contexts this HIP does not hold", None

    # ... linked to this ABHA address ...
    for context in contexts:
        if context.link_status != "linked" or (context.linked_abha_address or "").lower() != abha_address:
            return "Consent lists care contexts not linked to this ABHA address", None

    # ... and all of the same patient
    patient = db.get(Patient, contexts[0].patient_id)
    for context in contexts:
        if context.patient_id != patient.id:
            return "Consent mixes records of different patients", None
    for ref in refs:
        if ref["patientReference"] != patient.patient_code:
            return "Consent mixes records of different patients", None

    # Dates and record types
    start = parse_time(detail["permission"]["dateRange"]["from"])
    end = parse_time(detail["permission"]["dateRange"]["to"])
    if start > end or parse_time(detail["permission"]["dataEraseAt"]) < utcnow():
        return "Consent has expired (dataEraseAt passed) or its date range is invalid", patient
    hi_types = detail.get("hiTypes")
    if not hi_types or not set(hi_types) <= set(HI_TYPES.values()):
        return "Consent contains unsupported health information types", patient

    return None, patient


def consent_notify(db: Session, hospital: Hospital, consent_id: str, status: str, detail: dict | None = None) -> HipConsent:
    """ABDM tells us about a consent: GRANTED (with its details), or REVOKED / EXPIRED / DENIED."""
    query = select(HipConsent).where(HipConsent.hospital_id == hospital.id, HipConsent.consent_id == consent_id)
    consent = db.scalar(query)

    # Revoked, expired, ...: just update the status of the consent we have
    if status != "GRANTED":
        if consent:
            consent.status = status
            consent.status_reason = "Notified by the consent manager"
        return consent

    # Granted: check it and store it
    problem, patient = consent_problem(db, hospital, detail)
    permission = detail["permission"]

    if consent is None:
        consent = HipConsent(hospital_id=hospital.id, consent_id=consent_id, mode=MODE)
    consent.patient_id = patient.id if patient else None
    consent.abha_address = detail["patient"]["id"]
    consent.hiu_id = detail["hiu"]["id"]
    consent.purpose = detail["purpose"]["code"]
    consent.hi_types = detail["hiTypes"]
    consent.care_contexts = detail["careContexts"]
    consent.date_from = parse_time(permission["dateRange"]["from"])
    consent.date_to = parse_time(permission["dateRange"]["to"])
    consent.data_erase_at = parse_time(permission["dataEraseAt"])
    consent.artefact = detail

    if problem:
        consent.status = "REJECTED"
        consent.status_reason = problem
    else:
        consent.status = "GRANTED"
        consent.status_reason = None

    db.add(consent)
    return consent


# ---------------------------------------------------------------------------
# 5. Share the records
# ---------------------------------------------------------------------------

def _share_problem(consent: HipConsent | None, start: datetime | None, end: datetime | None,
                   hiu_keys: dict) -> str | None:
    """Why we must refuse to share, or None when everything is fine."""
    if consent is None or consent.status != "GRANTED":
        return "Consent not found or not active (granted)"
    if consent.data_erase_at < utcnow():
        return "Consent EXPIRED: exceeded dataEraseAt"
    if not (start and end and consent.date_from <= start <= end <= consent.date_to):
        return "Requested date range is outside the consented range"
    try:
        X25519PublicKey.from_public_bytes(base64.b64decode(hiu_keys["public"]))
        if len(base64.b64decode(hiu_keys["nonce"])) != 32:
            raise ValueError("the nonce must be 32 bytes")
    except (KeyError, ValueError) as exc:
        return f"Invalid key material: {exc}"
    return None


def share(db: Session, hospital: Hospital, consent_id: str, date_from: str, date_to: str, hiu_keys: dict) -> dict:
    """Encrypt the records covered by the consent for the requesting hospital (HIU)."""
    query = select(HipConsent).where(HipConsent.hospital_id == hospital.id, HipConsent.consent_id == consent_id)
    consent = db.scalar(query)
    start = parse_time(date_from)
    end = parse_time(date_to)

    problem = _share_problem(consent, start, end, hiu_keys)
    if problem:
        return {"error": f"Request refused: {problem}", "entries": [], "statusResponses": []}

    own_keys = new_keys()
    entries = []
    statuses = []

    references = [ref["careContextReference"] for ref in consent.care_contexts]
    query = select(CareContext).where(CareContext.hospital_id == hospital.id, CareContext.reference.in_(references))
    for context in db.scalars(query):
        # Is this record covered?
        if context.hi_type not in consent.hi_types:
            reason = "HI type not covered by the consent"
        elif not start <= context.record_date <= end:
            reason = "Record date is outside the requested date range"
        elif not context.fhir_record.hip_eligible:
            reason = "Record is no longer validated for sharing"
        else:
            reason = None

        if reason is None:
            content = json.dumps(context.fhir_record.bundle, separators=(",", ":"))
            entries.append({
                "content": encrypt(content, own_keys, hiu_keys["public"], hiu_keys["nonce"]),
                "media": "application/fhir+json",
                "checksum": hashlib.md5(content.encode()).hexdigest(),
                "careContextReference": context.reference,
            })

        statuses.append({
            "careContextReference": context.reference,
            "hiStatus": "ERRORED" if reason else "DELIVERED",
            "description": reason or "Done",
        })

    transaction_id = str(uuid.uuid4())
    audit(db, None, "hip.data_transfer", "consent", consent_id,
          {"transaction_id": transaction_id, "delivered": len(entries), "hiu": consent.hiu_id}, hospital_id=hospital.id)

    return {
        "transactionId": transaction_id,
        "sessionStatus": "TRANSFERRED" if entries else "FAILED",
        "hipId": hip_id(hospital),
        "message": f"{len(entries)} of {len(statuses)} record(s) encrypted and sent to {consent.hiu_id}",
        "entries": entries,
        "statusResponses": statuses,
        "keyMaterial": {"cryptoAlg": "ECDH", "curve": "Curve25519", "dhPublicKey": {"keyValue": own_keys["public"]},
                        "nonce": own_keys["nonce"]},
    }
