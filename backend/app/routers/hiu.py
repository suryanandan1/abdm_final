"""
External records (ABDM HIU): ask for a patient's records from other hospitals (logic in app/hiu.py).

    GET  /api/hiu/dashboard                          -> counts
    POST /api/hiu/requests                           -> new consent request (the patient must agree)
    GET  /api/hiu/requests                           -> list
    GET  /api/hiu/requests/{id}                      -> one request with its timeline
    GET  /api/hiu/patients/{id}/records              -> received records of a patient (doctors)
    GET  /api/hiu/records/{id}                       -> one received record
    POST /api/hiu/records/{id}/validate              -> HL7-validate a received record

Simulation buttons:
    POST /api/hiu/simulate/requests/{id}/decide      -> act as the patient: grant or deny
    POST /api/hiu/simulate/requests/{id}/revoke      -> act as the patient: revoke

decide() and revoke() are also used by the patient portal.
"""
import hashlib
import json
import uuid
from datetime import date, datetime, time, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import hip, hiu
from app.database import get_db
from app.fhir import LOINC, ClinicalContent, build_bundle
from app.models import CareContext, Doctor, HiuConsentRequest, HiuDataRequest, Hospital, Patient, RetrievedRecord, User
from app.schemas import ORMModel, Page, PatientSummary, UTCDateTime
from app.security import require
from app.services import Paging, audit, current_doctor, get_or_404, paginate

router = APIRouter(prefix="/hiu", tags=["hiu"])


def iso(value: datetime) -> str:
    """datetime -> '2026-01-05T10:00:00Z'"""
    return value.isoformat(timespec="seconds") + "Z"


class RequestOut(ORMModel):
    id: int
    patient: PatientSummary
    abha_address: str
    purpose_code: str
    hi_types: list
    date_from: UTCDateTime
    date_to: UTCDateTime
    data_erase_at: UTCDateTime
    reason: str | None
    status: str
    status_message: str | None
    created_at: UTCDateTime
    mode: str = hip.MODE
    consent_request_id: str | None = None


class RecordOut(ORMModel):
    id: int
    consent_artefact_id: str
    mode: str = hip.MODE
    source_hip_id: str | None
    source_name: str | None
    category: str
    record_date: UTCDateTime | None
    received_at: UTCDateTime
    care_context_reference: str
    checksum_ok: bool
    validation_status: str
    erase_at: UTCDateTime


class RequestIn(BaseModel):
    patient_id: int
    requester_doctor_id: int | None = None
    purpose_code: str
    hi_types: list[str]
    date_from: date
    date_to: date
    erase_at: date | None = None
    reason: str | None = Field(None, max_length=500)


@router.get("/dashboard")
def dashboard(user: User = Depends(require("hiu:read")), db: Session = Depends(get_db)):
    hiu.enforce_retention(db)

    # Number of requests per status, e.g. {"received": 3, "denied": 1}
    by_status_query = (select(HiuConsentRequest.status, func.count())
                       .where(HiuConsentRequest.hospital_id == user.hospital_id)
                       .group_by(HiuConsentRequest.status))
    requests = dict(db.execute(by_status_query).all())

    records = db.scalar(select(func.count()).select_from(RetrievedRecord)
                        .where(RetrievedRecord.hospital_id == user.hospital_id))

    start_of_today = datetime.combine(date.today(), time.min)
    new_today = db.scalar(select(func.count()).select_from(HiuConsentRequest)
                          .where(HiuConsentRequest.hospital_id == user.hospital_id,
                                 HiuConsentRequest.created_at >= start_of_today))

    counts = {"new_today": new_today, "records": records}
    for status in ("pending_consent", "granted", "denied", "retrieving", "received"):
        counts[status] = requests.get(status, 0)
    counts["failed"] = requests.get("failed", 0) + requests.get("revoked", 0) + requests.get("expired", 0)

    return {"mode": hip.MODE, "hiu_id": hip.hiu_id(user.hospital), "hospital": user.hospital.name,
            "requests": requests, "records": records, "counts": counts,
            "purposes": hiu.PURPOSES, "hi_types": hiu.HI_TYPES}


def end_of(day: date) -> datetime:
    """The last second of a day."""
    return datetime.combine(day, time.max.replace(microsecond=0))


@router.post("/requests", response_model=RequestOut, status_code=201)
def create_request(body: RequestIn, user: User = Depends(require("hiu:request")), db: Session = Depends(get_db)):
    patient = get_or_404(db, Patient, body.patient_id, user.hospital_id)

    # The requesting doctor: the one chosen, or else the signed-in doctor
    if body.requester_doctor_id:
        doctor = get_or_404(db, Doctor, body.requester_doctor_id, user.hospital_id)
    else:
        doctor = current_doctor(db, user)

    date_from = datetime.combine(body.date_from, time.min)
    date_to = end_of(body.date_to)
    erase_day = body.erase_at or date.today() + timedelta(days=30)   # default: keep for 30 days

    try:
        request = hiu.create_consent_request(db, user, patient, doctor, body.purpose_code, body.hi_types,
                                             date_from, date_to, end_of(erase_day), body.reason)
    except hiu.HiuError as exc:
        raise HTTPException(422, str(exc))
    db.commit()
    return request


@router.get("/requests", response_model=Page[RequestOut])
def list_requests(status: str | None = None, patient_id: int | None = None, paging: Paging = Depends(),
                  user: User = Depends(require("hiu:read")), db: Session = Depends(get_db)):
    hiu.enforce_retention(db)
    query = (select(HiuConsentRequest)
             .where(HiuConsentRequest.hospital_id == user.hospital_id)
             .order_by(HiuConsentRequest.id.desc()))
    if status:
        query = query.where(HiuConsentRequest.status.in_(status.split(",")))   # e.g. ?status=received,denied
    if patient_id:
        query = query.where(HiuConsentRequest.patient_id == patient_id)
    return paginate(db, query, paging)


@router.get("/requests/{request_id}")
def get_request(request_id: int, user: User = Depends(require("hiu:read")), db: Session = Depends(get_db)):
    request = get_or_404(db, HiuConsentRequest, request_id, user.hospital_id)
    names = hip.hospital_names(db, "hip")

    artefact_ids = [artefact.id for artefact in request.artefacts]
    transfers = db.scalars(select(HiuDataRequest)
                           .where(HiuDataRequest.artefact_id.in_(artefact_ids))
                           .order_by(HiuDataRequest.id)).all()

    # Timeline: request sent -> consents received -> data transfers
    timeline = [{"at": request.created_at, "kind": "consent_request", "direction": "sent", "status": "success",
                 "message": f"Consent request sent for {request.abha_address}"}]
    for artefact in request.artefacts:
        hospital_name = names.get(artefact.hip_id) or artefact.hip_id
        timeline.append({
            "at": artefact.fetched_at or request.created_at,
            "kind": "consent_artefact",
            "direction": "received",
            "status": "success" if artefact.status == "valid" else "failed",
            "message": f"{hospital_name}: {artefact.status_message or artefact.status}",
        })
    for transfer in transfers:
        if transfer.status == "received":
            transfer_status = "success"
        elif transfer.status in ("failed", "expired"):
            transfer_status = "failed"
        else:
            transfer_status = "pending"
        timeline.append({
            "at": transfer.updated_at or transfer.created_at,
            "kind": "data_transfer",
            "direction": "received",
            "status": transfer_status,
            "message": transfer.status_message or transfer.status,
        })

    def by_time(event):
        return event["at"]

    timeline_out = []
    for event in sorted(timeline, key=by_time):
        timeline_out.append({**event, "at": iso(event["at"])})

    artefacts_out = []
    for artefact in request.artefacts:
        artefacts_out.append({
            "id": artefact.id,
            "artefact_id": artefact.artefact_id,
            "status": artefact.status,
            "status_message": artefact.status_message,
            "hip_id": artefact.hip_id,
            "hip_name": names.get(artefact.hip_id),
            "hi_types": artefact.hi_types,
            "care_contexts": len(artefact.care_contexts or []),
        })

    transfers_out = []
    for transfer in transfers:
        transfers_out.append({
            "id": transfer.id,
            "artefact_id": transfer.artefact.artefact_id,
            "status": transfer.status,
            "status_message": transfer.status_message,
            "pages": transfer.pages_received,
            "expires_at": iso(transfer.expires_at),
        })

    return {
        "request": RequestOut.model_validate(request).model_dump(),
        "requester": request.requester_doctor.full_name,
        "artefacts": artefacts_out,
        "data_requests": transfers_out,
        "timeline": timeline_out,
    }


@router.get("/patients/{patient_id}/records")
def patient_records(patient_id: int, request: Request, user: User = Depends(require("hiu:records")),
                    db: Session = Depends(get_db)):
    patient = get_or_404(db, Patient, patient_id, user.hospital_id)
    hiu.enforce_retention(db)

    rows = db.scalars(select(RetrievedRecord)
                      .where(RetrievedRecord.hospital_id == user.hospital_id,
                             RetrievedRecord.patient_id == patient.id)
                      .order_by(RetrievedRecord.record_date.desc())).all()

    facts = []
    for row in rows:
        facts.append((row.id, hiu.describe(hiu.bundle_json(row))))

    audit(db, user, "hiu.records_view", "patient", patient.id, {"records": [row.id for row in rows]}, request)
    db.commit()
    return {
        "patient": PatientSummary.model_validate(patient).model_dump(),
        "timeline": hiu.timeline(facts),
        "records": [RecordOut.model_validate(row).model_dump() for row in rows],
        "lab_trends": hiu.lab_trends(facts),
    }


@router.get("/records/{record_id}")
def get_record(record_id: int, request: Request, user: User = Depends(require("hiu:records")),
               db: Session = Depends(get_db)):
    hiu.enforce_retention(db)
    row = get_or_404(db, RetrievedRecord, record_id, user.hospital_id)
    bundle = hiu.bundle_json(row)
    audit(db, user, "hiu.record_view", "retrieved_record", row.id, {"consent": row.consent_artefact_id}, request)
    db.commit()
    return {
        "record": RecordOut.model_validate(row).model_dump(),
        "facts": hiu.describe(bundle),
        "validation_issues": row.validation_issues,
        "original": bundle,
    }


@router.post("/records/{record_id}/validate", response_model=RecordOut)
def validate_record(record_id: int, user: User = Depends(require("hiu:records")), db: Session = Depends(get_db)):
    row = get_or_404(db, RetrievedRecord, record_id, user.hospital_id)
    hiu.validate_record(row.id)
    db.refresh(row)
    return row


# ---------------------------------------------------------------------------
# Where the records come from
# ---------------------------------------------------------------------------

def sources(db: Session, request: HiuConsentRequest, hi_types: list[str]) -> list[tuple[Hospital | None, list[dict]]]:
    """The other hospitals that linked matching records to this ABHA address: [(hospital, care contexts)].

    With only one hospital in the database, a made-up "Sunrise Clinic" (hospital None) answers instead.
    """
    if db.scalar(select(func.count(Hospital.id))) < 2:
        contexts = []
        for i in range(1, 6):
            contexts.append({"patientReference": "SUN-000777", "careContextReference": f"SUN-CC-{i}"})
        return [(None, contexts)]

    query = (select(CareContext, Patient)
             .join(Patient, Patient.id == CareContext.patient_id)
             .where(CareContext.link_status == "linked",
                    CareContext.hospital_id != request.hospital_id,
                    func.lower(CareContext.linked_abha_address) == request.abha_address.lower(),
                    CareContext.hi_type.in_(hi_types),
                    CareContext.record_date.between(request.date_from, request.date_to))
             .order_by(CareContext.id))

    found: dict[int, list[dict]] = {}   # hospital id -> its care contexts
    for context, patient in db.execute(query):
        if context.hospital_id not in found:
            found[context.hospital_id] = []
        found[context.hospital_id].append({"patientReference": patient.patient_code,
                                           "careContextReference": context.reference})

    result = []
    for hospital_id, contexts in found.items():
        result.append((db.get(Hospital, hospital_id), contexts))
    return result


def synthetic_clinic(patient: Patient, detail: dict, keys: dict) -> dict:
    """The made-up "Sunrise Clinic": builds 5 sample records, encrypts the consented ones and answers like a HIP."""
    clinic = Hospital(id=900, name="Sunrise Clinic (SIMULATED)", code="SUN", city="Pune", state="Maharashtra")
    doctor = Doctor(id=901, full_name="Dr. Kavya Menon (simulated)", registration_number="SIM-55555",
                    qualification="MBBS, MD")
    external = Patient(id=902, patient_code="SUN-000777", full_name=patient.full_name, gender=patient.gender,
                       date_of_birth=patient.date_of_birth, year_of_birth=patient.year_of_birth, mobile=patient.mobile)
    hba1c = {"system": LOINC, "code": "4548-4", "display": "Hemoglobin A1c/Hemoglobin.total in Blood"}

    def lab(key: str, when: datetime, value: float, conclusion: str) -> ClinicalContent:
        result = {"name": "HbA1c", "loinc": hba1c, "value": str(value), "value_num": value, "unit": "%",
                  "ref_high": 5.7, "interpretation": "H"}
        report = {"name": "HbA1c", "conclusion": conclusion, "issued": when, "interpreter": 901, "results": [result]}
        return ClinicalContent(record_type="DiagnosticReportRecord", key=key, title="HbA1c (synthetic)", date=when,
                               reports=[report])

    # care context reference -> (ABDM type, record)
    records = {
        "SUN-CC-1": ("OPConsultation", ClinicalContent(
            record_type="OPConsultRecord", key="sim-op-1", title="OP consultation (synthetic)",
            date=datetime(2025, 6, 10, 10),
            encounter={"start": datetime(2025, 6, 10, 9, 30)},
            conditions=[{"text": "Type 2 diabetes mellitus", "verification": "confirmed"}],
            text={"chief_complaint": "Follow-up of type 2 diabetes", "plan": "Continue metformin"})),
        "SUN-CC-2": ("Prescription", ClinicalContent(
            record_type="PrescriptionRecord", key="sim-rx-1", title="Prescription (synthetic)",
            date=datetime(2025, 6, 10, 10, 15),
            medications=[{"name": "Metformin 500 mg tablet", "dosage": "1 tablet", "route": "oral",
                          "frequency": "BD", "duration_days": 90}])),
        "SUN-CC-3": ("DiagnosticReport", lab("sim-lab-1", datetime(2025, 6, 10, 12), 8.1, "Raised HbA1c")),
        "SUN-CC-4": ("DiagnosticReport", lab("sim-lab-2", datetime(2025, 12, 1, 12), 7.2,
                                             "HbA1c improved but above target")),
        "SUN-CC-5": ("DischargeSummary", ClinicalContent(
            record_type="DischargeSummaryRecord", key="sim-ds-1", title="Discharge summary (synthetic)",
            date=datetime(2024, 11, 22, 11),
            encounter={"start": datetime(2024, 11, 20), "end": datetime(2024, 11, 22), "inpatient": True},
            conditions=[{"text": "Community acquired pneumonia", "verification": "confirmed",
                         "clinical_status": "resolved"}],
            text={"chief_complaint": "Fever and cough", "hospital_course": "Treated with antibiotics; recovered"})),
    }

    own_keys = hip.new_keys()
    date_range = detail["permission"]["dateRange"]
    start = hip.parse_time(date_range["from"])
    end = hip.parse_time(date_range["to"])

    entries = []
    for reference, (hi_type, content) in records.items():
        if hi_type in detail["hiTypes"] and start <= content.date <= end:
            text = json.dumps(build_bundle(content, external, clinic, doctor, [doctor]))
            entries.append({
                "content": hip.encrypt(text, own_keys, keys["public"], keys["nonce"]),
                "careContextReference": reference,
                "checksum": hashlib.md5(text.encode()).hexdigest(),
            })

    return {"transactionId": str(uuid.uuid4()), "entries": entries,
            "keyMaterial": {"dhPublicKey": {"keyValue": own_keys["public"]}, "nonce": own_keys["nonce"]}}


# ---------------------------------------------------------------------------
# The patient's answer (patient portal, or the staff simulation buttons)
# ---------------------------------------------------------------------------

class Decision(BaseModel):
    grant: bool
    hi_types: list[str] | None = None
    reason: str | None = None


@router.post("/simulate/requests/{request_id}/decide", response_model=RequestOut)
def simulate_decision(request_id: int, body: Decision, user: User = Depends(require("hiu:request")),
                      db: Session = Depends(get_db)):
    hip.require_staff_consent_simulation()
    request = get_or_404(db, HiuConsentRequest, request_id, user.hospital_id)
    return decide(db, request, body)


def decide(db: Session, request: HiuConsentRequest, body: Decision) -> HiuConsentRequest:
    """The patient's answer to a consent request: used by the patient portal and by the staff simulation buttons."""
    if request.status != "pending_consent":
        raise HTTPException(409, "The request is not waiting for consent")

    # Denied
    if not body.grant:
        request.status = "denied"
        request.status_message = "Consent denied"
        if body.reason:
            request.status_message += f": {body.reason}"
        db.commit()
        return request

    # Granted: the patient may allow fewer record types than were asked for
    allowed_types = set(body.hi_types or request.hi_types)
    hi_types = sorted(allowed_types & set(request.hi_types))

    found = sources(db, request, hi_types)
    if not found:
        raise HTTPException(409, f"No other hospital has records linked to {request.abha_address} of the requested "
                                 "types and dates. Link them first on that hospital's ABDM HIP page.")

    dates = {"from": iso(request.date_from), "to": iso(request.date_to)}

    # One consent per hospital that holds records
    for hospital, contexts in found:
        if hospital:
            provider_hip_id = hip.hip_id(hospital)
            provider_name = hospital.name
        else:
            provider_hip_id = "SIM_EXT_HIP_01"
            provider_name = "Sunrise Clinic (SIMULATED)"

        detail = {
            "consentId": str(uuid.uuid4()),
            "hip": {"id": provider_hip_id},
            "hiu": {"id": hip.hiu_id(request.hospital)},
            "patient": {"id": request.abha_address},
            "hiTypes": hi_types,
            "purpose": {"code": request.purpose_code, "text": hiu.PURPOSES[request.purpose_code]},
            "careContexts": contexts,
            "permission": {"accessMode": "VIEW", "dateRange": dates, "dataEraseAt": iso(request.data_erase_at)},
        }

        # 1. The provider hospital (HIP) is told about the consent
        if hospital:
            hip.consent_notify(db, hospital, detail["consentId"], "GRANTED", detail)

        # 2. We (HIU) store the consent and, if valid, ask the provider for the records
        artefact = hiu.accept_artefact(db, request, detail, provider_name)
        db.flush()
        if artefact.status == "valid":
            send = make_sender(db, hospital, detail, dates, request.patient)
            hiu.request_data(db, artefact, send)
    db.flush()

    # 3. Summary on the request
    artefact_ids = [artefact.artefact_id for artefact in request.artefacts]
    received = db.scalar(select(func.count()).select_from(RetrievedRecord)
                         .where(RetrievedRecord.consent_artefact_id.in_(artefact_ids)))
    valid = sum(1 for artefact in request.artefacts if artefact.status == "valid")
    if valid:
        request.status = "received"
        request.status_message = f"{received} record(s) received from {valid} provider(s)"
    else:
        request.status = "failed"
        request.status_message = "No valid consent artefact"
    db.commit()
    return request


def make_sender(db: Session, hospital: Hospital | None, detail: dict, dates: dict, patient: Patient):
    """A function that asks the provider for the records (used by hiu.request_data)."""

    def send(keys: dict) -> dict:
        if hospital:
            return hip.share(db, hospital, detail["consentId"], dates["from"], dates["to"], keys)
        return synthetic_clinic(patient, detail, keys)

    return send


@router.post("/simulate/requests/{request_id}/revoke", response_model=RequestOut)
def simulate_revoke(request_id: int, user: User = Depends(require("hiu:request")), db: Session = Depends(get_db)):
    hip.require_staff_consent_simulation()
    request = get_or_404(db, HiuConsentRequest, request_id, user.hospital_id)
    return revoke(db, request)


def revoke(db: Session, request: HiuConsentRequest) -> HiuConsentRequest:
    """The patient takes back a granted consent: providers stop sharing and received records are erased."""
    if request.status not in ("granted", "retrieving", "received"):
        raise HTTPException(409, "Only a granted consent can be revoked")

    for artefact in request.artefacts:
        provider = db.scalar(select(Hospital).where(Hospital.abdm_hip_id == artefact.hip_id))
        if provider:
            hip.consent_notify(db, provider, artefact.artefact_id, "REVOKED")

        artefact.status = "revoked"
        artefact.status_message = "Consent revoked by the patient"

        received = db.scalars(select(RetrievedRecord).where(RetrievedRecord.consent_artefact_id == artefact.artefact_id))
        for row in received:
            db.delete(row)

    request.status = "revoked"
    request.status_message = "Consent revoked by the patient; received records erased"
    db.commit()
    return request
