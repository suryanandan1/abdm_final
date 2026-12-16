"""
Patients: search, register, update and ABHA verification.

    GET    /api/patients                      -> search (doctors must type at least 2 characters)
    POST   /api/patients/duplicate-check      -> who might already be registered as this person
    POST   /api/patients                      -> register a patient
    GET    /api/patients/{id}                 -> one patient
    PATCH  /api/patients/{id}                 -> change details
    POST   /api/patients/{id}/abha/verify     -> mark the ABHA as checked by staff
    DELETE /api/patients/{id}/abha/verify     -> remove that mark
"""
import re
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app import abha_profile
from app.database import get_db
from app.models import Hospital, Patient, User, utcnow
from app.schemas import (AbhaVerifyRequest, DuplicateCandidate, Page, PatientCreate, PatientOut,
                         PatientSummary, PatientUpdate)
from app.security import permissions_for, require
from app.services import (Paging, audit, changed_fields, commit, find_duplicate_patients, get_or_404,
                          paginate)

router = APIRouter(prefix="/patients", tags=["patients"])

ABHA_FIELDS = ("abha_number", "abha_address")


def duplicates_for(db: Session, hospital_id: int, body: PatientCreate) -> list[dict]:
    return find_duplicate_patients(
        db, hospital_id,
        full_name=body.full_name, gender=body.gender, mobile=body.mobile, year_of_birth=body.year_of_birth,
        abha_number=body.abha_number, abha_address=body.abha_address,
    )


def duplicate_conflict(message: str, duplicates: list[dict]) -> HTTPException:
    """A 409 error that also lists the possible duplicates, so the screen can show them."""
    duplicate_list = []
    for duplicate in duplicates:
        candidate = DuplicateCandidate.model_validate(duplicate, from_attributes=True)
        duplicate_list.append(candidate.model_dump(mode="json"))
    return HTTPException(409, {"message": message, "duplicates": duplicate_list})


def clear_abha_verification(patient: Patient) -> None:
    patient.abha_verified = False
    patient.abha_verified_at = None
    patient.abha_verified_by_id = None
    patient.abha_verification_method = None


def ensure_abha_unique(db: Session, patient: Patient, data: dict) -> None:
    """Another patient of this hospital must not have the same ABHA number or address."""
    for field in ABHA_FIELDS:
        value = data.get(field)
        if not value:
            continue
        column = getattr(Patient, field)
        query = select(Patient.id).where(Patient.hospital_id == patient.hospital_id, column == value,
                                         Patient.id != patient.id)
        if db.scalar(query):
            label = field.replace("_", " ")
            raise HTTPException(409, f"Another patient is already registered with this {label}")


@router.get("", response_model=Page[PatientSummary])
def search_patients(q: str | None = Query(None, description="Patient ID, name, mobile or verified ABHA number/address"),
                    abha_verified: bool | None = None,
                    paging: Paging = Depends(),
                    user: User = Depends(require("patient:read")), db: Session = Depends(get_db)):
    search_text = (q or "").strip()

    # Without the "patient:list" permission (doctors) you must search; you cannot browse everyone
    if "patient:list" not in permissions_for(user) and len(search_text) < 2:
        raise HTTPException(403, "Search for a patient by name, patient ID, mobile or ABHA (at least two characters)")

    query = select(Patient).where(Patient.hospital_id == user.hospital_id).order_by(Patient.created_at.desc())

    if search_text:
        digits = re.sub(r"[\s\-]", "", search_text)
        is_number = digits.isdigit()

        # Match name or patient ID always ...
        conditions = [Patient.full_name.ilike(f"%{search_text}%"), Patient.patient_code.ilike(f"%{search_text}%")]
        # ... a mobile number when 4 or more digits are typed ...
        if is_number and len(digits) >= 4:
            conditions.append(Patient.mobile.contains(digits[-10:]))
        # ... and a *verified* ABHA number (14 digits) or ABHA address (has an @)
        if is_number and len(digits) == 14:
            conditions.append(and_(Patient.abha_number == digits, Patient.abha_verified.is_(True)))
        if "@" in search_text:
            conditions.append(and_(Patient.abha_address == search_text.lower(), Patient.abha_verified.is_(True)))

        query = query.where(or_(*conditions))

    if abha_verified is not None:
        query = query.where(Patient.abha_verified == abha_verified)
    return paginate(db, query, paging)


@router.post("/duplicate-check", response_model=list[DuplicateCandidate])
def check_duplicates(body: PatientCreate, user: User = Depends(require("patient:create")),
                     db: Session = Depends(get_db)):
    return duplicates_for(db, user.hospital_id, body)


@router.post("", response_model=PatientOut, status_code=201)
def register_patient(body: PatientCreate, request: Request,
                     user: User = Depends(require("patient:create")), db: Session = Depends(get_db)):
    # 1. Duplicate check. Same ABHA = always refused; other look-alikes need confirm_not_duplicate=true
    duplicates = duplicates_for(db, user.hospital_id, body)
    exact = [d for d in duplicates if d["level"] == "exact"]
    if exact:
        raise duplicate_conflict("A patient with this ABHA identifier is already registered.", exact)
    if duplicates and not body.confirm_not_duplicate:
        raise duplicate_conflict("Possible duplicate patients found. Review them before registering.", duplicates)

    # 2. Details shared from ABDM after the patient approved (optional)
    shared = None
    if body.abha_profile_request_id is not None:
        try:
            shared = abha_profile.use_for_registration(db, body.abha_profile_request_id, user.hospital_id,
                                                       body.abha_address, body.abha_number)
        except abha_profile.ProfileError as exc:
            raise HTTPException(422, str(exc))

    # 3. Save the patient. The patient code (e.g. CGH-000012) needs the id, so a temporary code is used first
    data = body.model_dump(exclude={"age", "confirm_not_duplicate", "abha_profile_request_id"})
    patient = Patient(hospital_id=user.hospital_id, patient_code=uuid4().hex, year_of_birth=body.year_of_birth,
                      registered_by_id=user.id, **data)
    db.add(patient)
    db.flush()
    hospital_code = db.get(Hospital, user.hospital_id).code
    patient.patient_code = f"{hospital_code}-{patient.id:06d}"

    details = {"patient_code": patient.patient_code}

    # 4. ABDM shared these details after the patient approved, so the ABHA is verified by ABDM
    if shared:
        if not patient.abha_number:
            patient.abha_number = shared.profile.get("abha_number")
        patient.abha_verified = True
        patient.abha_verified_at = utcnow()
        patient.abha_verified_by_id = user.id
        patient.abha_verification_method = f"abdm_profile_{shared.method}"

        # The shared details can be used only once
        shared.status = "used"
        shared.used_by_patient_id = patient.id
        shared.profile = None
        shared.message = f"Used to register {patient.patient_code}"
        details["abha_profile_request_id"] = shared.id

    if duplicates:
        details["duplicate_warning_overridden"] = [d["patient"].patient_code for d in duplicates]

    audit(db, user, "patient.create", "patient", patient.id, details, request)
    return commit(db, patient)


@router.get("/{patient_id}", response_model=PatientOut)
def get_patient(patient_id: int, request: Request,
                user: User = Depends(require("patient:read")), db: Session = Depends(get_db)):
    patient = get_or_404(db, Patient, patient_id, user.hospital_id)
    audit(db, user, "patient.view", "patient", patient.id, request=request)
    db.commit()
    return patient


@router.patch("/{patient_id}", response_model=PatientOut)
def update_patient(patient_id: int, body: PatientUpdate, request: Request,
                   user: User = Depends(require("patient:update")), db: Session = Depends(get_db)):
    patient = get_or_404(db, Patient, patient_id, user.hospital_id)
    data = body.model_dump(exclude_unset=True)   # only the fields that were sent

    for required_field in ("full_name", "gender", "mobile"):
        if required_field in data and data[required_field] is None:
            raise HTTPException(422, "Name, gender and mobile number cannot be empty")

    # Date of birth or age changed: store the date and the year of birth instead of the age
    if "date_of_birth" in data or "age" in data:
        data.pop("age", None)
        if body.year_of_birth is None:
            raise HTTPException(422, "Provide either date of birth or age")
        data["date_of_birth"] = body.date_of_birth
        data["year_of_birth"] = body.year_of_birth

    ensure_abha_unique(db, patient, data)

    abha_changed = False
    for field in ABHA_FIELDS:
        if field in data and data[field] != getattr(patient, field):
            abha_changed = True

    changes = changed_fields(patient, data)

    # A new ABHA has to be verified again
    if abha_changed and patient.abha_verified:
        clear_abha_verification(patient)
        changes["abha_verified"] = ["True", "False"]

    if changes:
        audit(db, user, "patient.update", "patient", patient.id, {"changed_fields": sorted(changes)}, request)
        db.commit()
        db.refresh(patient)
    return patient


@router.post("/{patient_id}/abha/verify", response_model=PatientOut)
def verify_abha(patient_id: int, body: AbhaVerifyRequest, request: Request,
                user: User = Depends(require("abha:verify")), db: Session = Depends(get_db)):
    patient = get_or_404(db, Patient, patient_id, user.hospital_id)
    if not (patient.abha_number or patient.abha_address):
        raise HTTPException(400, "Patient has no ABHA number or ABHA address to verify")
    if patient.abha_verified:
        raise HTTPException(400, "ABHA is already verified")

    patient.abha_verified = True
    patient.abha_verified_at = utcnow()
    patient.abha_verified_by_id = user.id
    patient.abha_verification_method = body.method
    audit(db, user, "patient.abha_verified", "patient", patient.id, {"method": body.method, "note": body.note}, request)
    return commit(db, patient)


@router.delete("/{patient_id}/abha/verify", response_model=PatientOut)
def revoke_abha_verification(patient_id: int, request: Request,
                             user: User = Depends(require("abha:verify")), db: Session = Depends(get_db)):
    patient = get_or_404(db, Patient, patient_id, user.hospital_id)
    if not patient.abha_verified:
        raise HTTPException(400, "ABHA is not verified")

    clear_abha_verification(patient)
    audit(db, user, "patient.abha_unverified", "patient", patient.id, request=request)
    return commit(db, patient)
