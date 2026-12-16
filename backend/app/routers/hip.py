"""
ABDM HIP page: this hospital sharing its records (the logic is in app/hip.py).

    GET  /api/hip/status                                  -> mode, IDs and counts
    GET  /api/hip/network                                 -> all active hospitals and their ABDM IDs
    GET  /api/hip/patients/{id}                           -> a patient's link, care contexts and consents
    POST /api/hip/patients/{id}/link-token                -> verify the ABHA address with ABDM
    POST /api/hip/patients/{id}/care-contexts/link        -> link records to the ABHA address
    GET  /api/hip/care-contexts                           -> all care contexts
    GET  /api/hip/consents                                -> consents received from ABDM

Simulation buttons (for demos):
    POST /api/hip/simulate/abha                           -> add an account to the simulated ABHA registry
    POST /api/hip/simulate/consent                        -> pretend the patient granted consent
    POST /api/hip/simulate/health-information             -> pretend another hospital asked for the records
"""
import hashlib
import json
import uuid
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import hip
from app.database import get_db
from app.models import CareContext, HipConsent, HipPatientLink, Hospital, Patient, User
from app.routers.fhir import validator_available
from app.schemas import ORMModel, Page, PatientSummary, UTCDateTime
from app.security import require
from app.services import Paging, get_or_404, paginate

router = APIRouter(prefix="/hip", tags=["hip"])


class CareContextOut(ORMModel):
    id: int
    patient_id: int
    reference: str
    display: str
    hi_type: str
    record_date: UTCDateTime
    link_status: str
    linked_abha_address: str | None
    link_method: str | None
    linked_at: UTCDateTime | None
    fhir_record_id: int


class ConsentOut(ORMModel):
    consent_id: str
    status: str
    status_reason: str | None
    patient: PatientSummary | None
    abha_address: str | None
    hiu_id: str | None
    hiu_name: str | None = None
    purpose: str | None
    hi_types: list
    care_contexts: list
    date_from: UTCDateTime | None
    date_to: UTCDateTime | None
    data_erase_at: UTCDateTime | None
    created_at: UTCDateTime


def consents_out(db: Session, rows) -> list[dict]:
    """Consents for the screen, with the name of the hospital that asked."""
    names = hip.hospital_names(db, "hiu")
    result = []
    for consent in rows:
        data = ConsentOut.model_validate(consent).model_dump()
        data["hiu_name"] = names.get(consent.hiu_id)
        result.append(data)
    return result


@router.get("/status")
def hip_status(user: User = Depends(require("hip:read")), db: Session = Depends(get_db)):

    def count(model, *conditions) -> int:
        query = select(func.count()).select_from(model).where(model.hospital_id == user.hospital_id, *conditions)
        return db.scalar(query)

    counts = {
        "verified_links": count(HipPatientLink, HipPatientLink.status == "verified"),
        "care_contexts": count(CareContext),
        "linked_care_contexts": count(CareContext, CareContext.link_status == "linked"),
        "active_consents": count(HipConsent, HipConsent.status == "GRANTED"),
    }
    return {
        "mode": hip.MODE,
        "hip_id": hip.hip_id(user.hospital),
        "hiu_id": hip.hiu_id(user.hospital),
        "fhir_validator": validator_available(),
        "counts": counts,
    }


@router.get("/network")
def network(user: User = Depends(require("hip:read")), db: Session = Depends(get_db)):
    hospitals = []
    query = select(Hospital).where(Hospital.is_active.is_(True)).order_by(Hospital.id)
    for hospital in db.scalars(query):
        hospitals.append({
            "id": hospital.id,
            "name": hospital.name,
            "code": hospital.code,
            "city": hospital.city,
            "state": hospital.state,
            "hip_id": hip.hip_id(hospital),
            "hiu_id": hip.hiu_id(hospital),
            "this_hospital": hospital.id == user.hospital_id,
        })
    return {"hospitals": hospitals}


@router.get("/patients/{patient_id}")
def patient_overview(patient_id: int, user: User = Depends(require("hip:read")), db: Session = Depends(get_db)):
    patient = get_or_404(db, Patient, patient_id, user.hospital_id)
    contexts = hip.sync_care_contexts(db, patient)   # creates care contexts for new validated records
    db.commit()

    link = db.scalar(select(HipPatientLink).where(HipPatientLink.patient_id == patient.id))
    link_out = None
    if link:
        link_out = {"abha_address": link.abha_address, "status": link.status, "message": link.message}

    consents = db.scalars(select(HipConsent).where(HipConsent.patient_id == patient.id).order_by(HipConsent.id.desc()))

    return {
        "patient": PatientSummary.model_validate(patient).model_dump(),
        "abha_verification_method": patient.abha_verification_method,
        "link": link_out,
        "care_contexts": [CareContextOut.model_validate(c).model_dump() for c in contexts],
        "consents": consents_out(db, consents),
    }


@router.post("/patients/{patient_id}/link-token")
def verify_abha(patient_id: int, user: User = Depends(require("hip:manage")), db: Session = Depends(get_db)):
    patient = get_or_404(db, Patient, patient_id, user.hospital_id)
    try:
        link = hip.verify_abha(db, user, patient)
    except hip.HipError as exc:
        raise HTTPException(422, str(exc))
    db.commit()
    return {"status": link.status, "message": link.message}


class LinkSelection(BaseModel):
    care_context_ids: list[int]


@router.post("/patients/{patient_id}/care-contexts/link")
def link_care_contexts(patient_id: int, body: LinkSelection, user: User = Depends(require("hip:manage")),
                       db: Session = Depends(get_db)):
    patient = get_or_404(db, Patient, patient_id, user.hospital_id)

    query = select(CareContext).where(CareContext.id.in_(body.care_context_ids), CareContext.patient_id == patient.id)
    contexts = db.scalars(query).all()

    # Every selected id must be an unlinked care context of this patient
    all_found = len(contexts) == len(set(body.care_context_ids))
    any_linked = any(context.link_status == "linked" for context in contexts)
    if not all_found or any_linked:
        raise HTTPException(422, "Select unlinked care contexts of this patient")

    try:
        message = hip.link_care_contexts(db, user, patient, contexts)
    except hip.HipError as exc:
        raise HTTPException(422, str(exc))
    db.commit()
    return {"status": "linked", "message": message}


@router.get("/care-contexts", response_model=Page[CareContextOut])
def list_care_contexts(link_status: str | None = None, paging: Paging = Depends(),
                       user: User = Depends(require("hip:read")), db: Session = Depends(get_db)):
    query = select(CareContext).where(CareContext.hospital_id == user.hospital_id).order_by(CareContext.id.desc())
    if link_status:
        query = query.where(CareContext.link_status == link_status)
    return paginate(db, query, paging)


@router.get("/consents", response_model=Page[ConsentOut])
def list_consents(status: str | None = None, paging: Paging = Depends(),
                  user: User = Depends(require("hip:read")), db: Session = Depends(get_db)):
    query = select(HipConsent).where(HipConsent.hospital_id == user.hospital_id).order_by(HipConsent.id.desc())
    if status:
        query = query.where(HipConsent.status == status)
    result = paginate(db, query, paging)
    result["items"] = consents_out(db, result["items"])
    return result


# ---------------------------------------------------------------------------
# Simulation buttons
# ---------------------------------------------------------------------------

class SimAbha(BaseModel):
    abha_address: str
    name: str
    gender: str
    year_of_birth: int
    abha_number: str | None = None


@router.post("/simulate/abha")
def simulate_abha(body: SimAbha, _: User = Depends(require("hip:manage"))):
    hip.registry[body.abha_address.lower()] = {
        "name": body.name,
        "gender": body.gender,
        "yearOfBirth": body.year_of_birth,
        "abhaNumber": body.abha_number,
    }
    return {"message": f"Simulated ABHA account {body.abha_address} created"}


class SimConsent(BaseModel):
    patient_id: int
    care_context_ids: list[int] | None = None
    hi_types: list[str] | None = None
    date_from: date
    date_to: date
    erase_at: datetime
    status: str = "GRANTED"
    consent_id: str | None = None


@router.post("/simulate/consent")
def simulate_consent(body: SimConsent, user: User = Depends(require("hip:manage")), db: Session = Depends(get_db)):
    hip.require_staff_consent_simulation()
    patient = get_or_404(db, Patient, body.patient_id, user.hospital_id)

    # The patient's linked care contexts (all of them, or only the selected ones)
    contexts = []
    for context in db.scalars(select(CareContext).where(CareContext.patient_id == patient.id)):
        selected = body.care_context_ids is None or context.id in body.care_context_ids
        if context.link_status == "linked" and selected:
            contexts.append(context)
    if not contexts and body.status == "GRANTED":
        raise HTTPException(422, "The patient has no linked care contexts to consent to")

    consent_id = body.consent_id or str(uuid.uuid4())
    if contexts:
        abha_address = contexts[0].linked_abha_address
    else:
        abha_address = patient.abha_address or ""
    hi_types = body.hi_types or sorted({context.hi_type for context in contexts})
    erase_at = body.erase_at.isoformat()
    if body.erase_at.tzinfo is None:
        erase_at += "Z"

    # A consent artefact as ABDM would send it
    detail = {
        "consentId": consent_id,
        "hip": {"id": hip.hip_id(user.hospital)},
        "hiu": {"id": "SIM_HIU_001"},
        "patient": {"id": abha_address},
        "careContexts": [{"patientReference": patient.patient_code, "careContextReference": c.reference}
                         for c in contexts],
        "purpose": {"text": "Care Management", "code": "CAREMGT"},
        "hiTypes": hi_types,
        "permission": {
            "accessMode": "VIEW",
            "dateRange": {"from": f"{body.date_from}T00:00:00Z", "to": f"{body.date_to}T23:59:59Z"},
            "dataEraseAt": erase_at,
        },
    }
    consent = hip.consent_notify(db, user.hospital, consent_id, body.status.upper(), detail)
    db.commit()

    if consent:
        return {"consent_id": consent_id, "status": consent.status, "status_reason": consent.status_reason}
    return {"consent_id": consent_id, "status": body.status.upper(), "status_reason": None}


class SimRequest(BaseModel):
    consent_id: str
    date_from: date
    date_to: date


@router.post("/simulate/health-information")
def simulate_health_information(body: SimRequest, user: User = Depends(require("hip:manage")),
                                db: Session = Depends(get_db)):
    # Act as the other hospital: make keys, ask for the records, then decrypt what we "received"
    keys = hip.new_keys()
    reply = hip.share(db, user.hospital, body.consent_id, f"{body.date_from}T00:00:00Z", f"{body.date_to}T23:59:59Z",
                      keys)
    db.commit()

    received = []
    for entry in reply["entries"]:
        material = reply["keyMaterial"]
        content = hip.decrypt(entry["content"], keys, material["dhPublicKey"]["keyValue"], material["nonce"])
        bundle = json.loads(content)
        profile_url = bundle["entry"][0]["resource"]["meta"]["profile"][0]
        received.append({
            "careContextReference": entry["careContextReference"],
            "checksum_ok": hashlib.md5(content.encode()).hexdigest() == entry["checksum"],
            "profile": profile_url.rsplit("/", 1)[-1],
            "resources": len(bundle["entry"]),
        })

    return {
        "error": reply.get("error"),
        "message": reply.get("message"),
        "session_status": reply.get("sessionStatus"),
        "status_responses": reply["statusResponses"],
        "received_by_hiu": received,
    }
