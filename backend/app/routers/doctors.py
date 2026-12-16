"""
Doctors of the hospital.

    GET   /api/doctors        -> list (search with ?q=)
    GET   /api/doctors/{id}   -> one doctor
    POST  /api/doctors        -> add a doctor (hospital administrator)
    PATCH /api/doctors/{id}   -> change a doctor
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Doctor, User
from app.schemas import DoctorCreate, DoctorOut, DoctorUpdate, Page
from app.security import require
from app.services import Paging, audit, changed_fields, commit, get_or_404, paginate

router = APIRouter(prefix="/doctors", tags=["doctors"])


def validate_doctor(db: Session, hospital_id: int, data: dict, doctor_id: int | None = None) -> None:
    """Checks before saving a doctor. `doctor_id` is the doctor being edited (None for a new one)."""
    own_id = doctor_id or 0

    # 1. The registration number must be unique in this hospital
    registration_number = data.get("registration_number")
    if registration_number:
        query = select(Doctor.id).where(Doctor.hospital_id == hospital_id,
                                        Doctor.registration_number == registration_number,
                                        Doctor.id != own_id)
        if db.scalar(query):
            raise HTTPException(409, "A doctor with this registration number already exists")

    # 2. A linked login must be a doctor account of this hospital, not linked to another doctor yet
    user_id = data.get("user_id")
    if user_id:
        linked = db.get(User, user_id)
        if linked is None or linked.hospital_id != hospital_id or linked.role_code != "doctor":
            raise HTTPException(400, "Linked user must be a staff account with the Doctor role")
        query = select(Doctor.id).where(Doctor.user_id == linked.id, Doctor.id != own_id)
        if db.scalar(query):
            raise HTTPException(409, "This user account is already linked to another doctor")


@router.get("", response_model=Page[DoctorOut])
def list_doctors(q: str | None = None, is_active: bool | None = None,
                 paging: Paging = Depends(),
                 user: User = Depends(require("doctor:read")), db: Session = Depends(get_db)):
    query = select(Doctor).where(Doctor.hospital_id == user.hospital_id).order_by(Doctor.full_name)
    if q:
        like = f"%{q.strip()}%"
        query = query.where(or_(Doctor.full_name.ilike(like), Doctor.specialization.ilike(like),
                                Doctor.department.ilike(like), Doctor.registration_number.ilike(like)))
    if is_active is not None:
        query = query.where(Doctor.is_active == is_active)
    return paginate(db, query, paging)


@router.get("/{doctor_id}", response_model=DoctorOut)
def get_doctor(doctor_id: int, user: User = Depends(require("doctor:read")), db: Session = Depends(get_db)):
    return get_or_404(db, Doctor, doctor_id, user.hospital_id)


@router.post("", response_model=DoctorOut, status_code=201)
def create_doctor(body: DoctorCreate, request: Request,
                  user: User = Depends(require("doctor:manage")), db: Session = Depends(get_db)):
    data = body.model_dump()
    validate_doctor(db, user.hospital_id, data)

    doctor = Doctor(hospital_id=user.hospital_id, **data)
    db.add(doctor)
    db.flush()   # gives the new doctor its id

    audit(db, user, "doctor.create", "doctor", doctor.id,
          {"name": doctor.full_name, "registration_number": doctor.registration_number}, request)
    return commit(db, doctor)


@router.patch("/{doctor_id}", response_model=DoctorOut)
def update_doctor(doctor_id: int, body: DoctorUpdate, request: Request,
                  user: User = Depends(require("doctor:manage")), db: Session = Depends(get_db)):
    doctor = get_or_404(db, Doctor, doctor_id, user.hospital_id)
    data = body.model_dump(exclude_unset=True)   # only the fields that were sent

    # These may be left out, but not sent as empty
    for required_field in ("full_name", "registration_number", "is_active"):
        if required_field in data and data[required_field] is None:
            raise HTTPException(422, "Name, registration number and status cannot be empty")

    validate_doctor(db, user.hospital_id, data, doctor.id)

    changes = changed_fields(doctor, data)
    if changes:
        audit(db, user, "doctor.update", "doctor", doctor.id, {"changes": changes}, request)
        db.commit()
        db.refresh(doctor)
    return doctor
