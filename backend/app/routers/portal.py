"""
The patient's own portal.

A patient signs in with their ABHA address (the account's username). They see approved records from every
hospital whose patient record carries that ABHA address *and* has verified it, and they answer consent
requests made for that ABHA address. They never see anyone else's data or any staff screen.

    GET  /api/portal/me                               -> my records from every hospital
    GET  /api/portal/consents                         -> hospitals asking to see my records
    POST /api/portal/consents/{id}/decide             -> grant or deny
    POST /api/portal/consents/{id}/revoke             -> take back a granted consent
    GET  /api/portal/profile-requests                 -> hospitals asking for my basic details
    POST /api/portal/profile-requests/{id}/decide     -> share them or not
"""
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import AbhaProfileRequest, Encounter, HiuConsentRequest, Hospital, Patient, Prescription, Role, User
from app.schemas import ConditionOut, DoctorBrief, ORMModel, PrescriptionItemOut, UTCDateTime
from app.security import PATIENT, hash_password, require
from app.services import audit

router = APIRouter(prefix="/portal", tags=["portal"])
APPROVED = "approved"


class PortalProfile(ORMModel):
    patient_code: str
    full_name: str
    gender: str
    date_of_birth: date | None
    year_of_birth: int
    mobile: str
    address_line: str | None
    city: str | None
    state: str | None
    pincode: str | None
    abha_number: str | None
    abha_address: str | None
    abha_verified: bool
    emergency_contact_name: str | None
    emergency_contact_phone: str | None
    emergency_contact_relation: str | None


class PortalVisit(ORMModel):
    id: int
    visit_at: UTCDateTime
    doctor: DoctorBrief
    chief_complaint: str | None
    clinical_findings: str | None
    vitals: dict | None
    treatment_plan: str | None
    follow_up_instructions: str | None
    follow_up_date: date | None
    conditions: list[ConditionOut]


class PortalPrescription(ORMModel):
    id: int
    prescription_date: date
    doctor: DoctorBrief
    notes: str | None
    items: list[PrescriptionItemOut]


class ConsentOut(ORMModel):
    id: int
    hospital_name: str
    requester: str
    purpose: str
    hi_types: list[str]
    date_from: UTCDateTime
    date_to: UTCDateTime
    data_erase_at: UTCDateTime
    reason: str | None
    status: str
    status_message: str | None
    created_at: UTCDateTime


class ConsentDecision(BaseModel):
    grant: bool
    hi_types: list[str] | None = None


# ---------------------------------------------------------------------------
# Patient accounts and "my records"
# ---------------------------------------------------------------------------

def create_patient_account(db: Session, abha_address: str, full_name: str, password: str) -> User:
    """One sign-in per ABHA address (the username), not tied to any single hospital."""
    username = abha_address.strip().lower()
    if "@" not in username:
        raise ValueError(f"{abha_address!r} is not an ABHA address")
    if db.scalar(select(User.id).where(User.username == username)):
        raise ValueError(f"An account for {username} already exists")

    role = db.scalar(select(Role).where(Role.code == PATIENT))
    if role is None:
        raise ValueError("The patient role is missing; run python init_db.py first")

    user = User(hospital_id=None, role_id=role.id, username=username, password_hash=hash_password(password),
                full_name=full_name)
    db.add(user)
    db.flush()
    return user


def abha_of(user: User = Depends(require("portal:view"))) -> str:
    """The signed-in patient's ABHA address (their username)."""
    if user.hospital_id is not None or "@" not in user.username:
        raise HTTPException(404, "This account is not linked to an ABHA address")
    return user.username


def my_patient_records(db: Session, abha: str) -> list[Patient]:
    """This person's patient record at every active hospital where their ABHA is verified."""
    query = (select(Patient)
             .join(Hospital, Hospital.id == Patient.hospital_id)
             .where(func.lower(Patient.abha_address) == abha,
                    Patient.abha_verified.is_(True),
                    Hospital.is_active.is_(True))
             .order_by(Hospital.name))
    return db.scalars(query).all()


def hospital_record(db: Session, patient: Patient) -> dict:
    """The approved visits and prescriptions of one patient record."""
    visits_query = (select(Encounter)
                    .where(Encounter.patient_id == patient.id, Encounter.status == APPROVED)
                    .order_by(Encounter.visit_at.desc()))
    visits = db.scalars(visits_query).all()

    prescriptions_query = (select(Prescription)
                           .where(Prescription.patient_id == patient.id, Prescription.status == APPROVED)
                           .order_by(Prescription.prescription_date.desc(), Prescription.id.desc()))
    prescriptions = db.scalars(prescriptions_query).all()

    return {
        "hospital_name": db.get(Hospital, patient.hospital_id).name,
        "profile": PortalProfile.model_validate(patient).model_dump(),
        "visits": [PortalVisit.model_validate(visit).model_dump() for visit in visits],
        "prescriptions": [PortalPrescription.model_validate(p).model_dump() for p in prescriptions],
    }


@router.get("/me")
def my_record(abha: str = Depends(abha_of), db: Session = Depends(get_db)):
    hospitals = []
    for patient in my_patient_records(db, abha):
        hospitals.append(hospital_record(db, patient))
    return {"abha_address": abha, "hospitals": hospitals}


# ---------------------------------------------------------------------------
# Consent: the patient answers requests made for their ABHA address by any hospital on the network
# ---------------------------------------------------------------------------

def consent_out(r: HiuConsentRequest) -> dict:
    from app import hiu   # imported here to avoid a circular import

    data = {
        "id": r.id,
        "hospital_name": r.hospital.name,
        "requester": r.requester_doctor.full_name,
        "purpose": hiu.PURPOSES.get(r.purpose_code, r.purpose_code),
        "hi_types": r.hi_types,
        "date_from": r.date_from,
        "date_to": r.date_to,
        "data_erase_at": r.data_erase_at,
        "reason": r.reason,
        "status": r.status,
        "status_message": r.status_message,
        "created_at": r.created_at,
    }
    return ConsentOut.model_validate(data).model_dump()


def own_consent(db: Session, request_id: int, abha: str) -> HiuConsentRequest:
    """A consent request made for this patient's ABHA address."""
    consent = db.get(HiuConsentRequest, request_id)
    if consent is None or consent.abha_address.lower() != abha:
        raise HTTPException(404, "Consent request not found")
    return consent


@router.get("/consents")
def my_consents(abha: str = Depends(abha_of), db: Session = Depends(get_db)):
    query = (select(HiuConsentRequest)
             .where(func.lower(HiuConsentRequest.abha_address) == abha)
             .order_by(HiuConsentRequest.id.desc()))
    return [consent_out(r) for r in db.scalars(query)]


@router.post("/consents/{request_id}/decide")
def decide_consent(request_id: int, body: ConsentDecision, request: Request, abha: str = Depends(abha_of),
                   user: User = Depends(require("portal:view")), db: Session = Depends(get_db)):
    from app.routers.hiu import Decision, decide   # imported here to avoid a circular import

    consent = own_consent(db, request_id, abha)
    action = "portal.consent_granted" if body.grant else "portal.consent_denied"
    audit(db, user, action, "hiu_consent_request", consent.id, {"hi_types": body.hi_types}, request,
          hospital_id=consent.hospital_id)

    reason = None if body.grant else "Declined by the patient"
    decision = Decision(grant=body.grant, hi_types=body.hi_types, reason=reason)
    return consent_out(decide(db, consent, decision))


@router.post("/consents/{request_id}/revoke")
def revoke_consent(request_id: int, request: Request, abha: str = Depends(abha_of),
                   user: User = Depends(require("portal:view")), db: Session = Depends(get_db)):
    from app.routers.hiu import revoke   # imported here to avoid a circular import

    consent = own_consent(db, request_id, abha)
    audit(db, user, "portal.consent_revoked", "hiu_consent_request", consent.id, request=request,
          hospital_id=consent.hospital_id)
    return consent_out(revoke(db, consent))


# ---------------------------------------------------------------------------
# Basic details: hospitals asking for the patient's ABHA profile (name, gender, date of birth, mobile, address)
# ---------------------------------------------------------------------------

class ProfileDecision(BaseModel):
    approve: bool


@router.get("/profile-requests")
def my_profile_requests(abha: str = Depends(abha_of), db: Session = Depends(get_db)):
    from app import abha_profile
    from app.routers.abha_profile import portal_out

    query = (select(AbhaProfileRequest)
             .where(AbhaProfileRequest.abha_address == abha)
             .order_by(AbhaProfileRequest.id.desc())
             .limit(20))
    rows = db.scalars(query).all()
    for row in rows:
        abha_profile.refresh(row)   # mark old ones expired
    db.commit()
    return [portal_out(row) for row in rows]


@router.post("/profile-requests/{request_id}/decide")
def decide_profile_request(request_id: int, body: ProfileDecision, request: Request, abha: str = Depends(abha_of),
                           user: User = Depends(require("portal:view")), db: Session = Depends(get_db)):
    from app import abha_profile
    from app.routers.abha_profile import portal_out

    profile_request = db.get(AbhaProfileRequest, request_id)
    if profile_request is None or profile_request.abha_address != abha:
        raise HTTPException(404, "Request not found")

    try:
        abha_profile.decide(db, profile_request, body.approve, "ABHA app")
    except abha_profile.ProfileError as exc:
        raise HTTPException(422, str(exc))

    action = "portal.profile_shared" if body.approve else "portal.profile_declined"
    audit(db, user, action, "abha_profile_request", profile_request.id, request=request,
          hospital_id=profile_request.hospital_id)
    db.commit()
    return portal_out(profile_request)
