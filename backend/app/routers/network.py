"""
The network administrator's pages: manage every hospital and its staff accounts.

    GET   /api/network/hospitals                 -> all hospitals with their numbers
    POST  /api/network/hospitals                 -> add a hospital (optionally with its first administrator)
    GET   /api/network/hospitals/{id}            -> one hospital
    PATCH /api/network/hospitals/{id}            -> change it, or (de)activate it
    GET   /api/network/roles                     -> staff roles
    GET   /api/network/hospitals/{id}/staff      -> staff of a hospital
    POST  /api/network/hospitals/{id}/staff      -> add a staff account
    PATCH /api/network/staff/{user_id}           -> change a staff account

The network administrator never sees patient or clinical data.
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import CareContext, Doctor, Hospital, Patient, Role, User
from app.routers.hospital import check_unique_ids, update_hospital_profile
from app.routers.staff import create_staff_account, hospital_roles, staff_query, update_staff_account
from app.schemas import (NetworkHospitalCreate, NetworkHospitalOut, NetworkHospitalUpdate, Page, RoleCode, RoleOut,
                         StaffCreate, StaffUpdate, UserOut)
from app.security import PATIENT, require, revoke_tokens
from app.services import Paging, audit, paginate

router = APIRouter(prefix="/network", tags=["network administration"])
network_admin = require("network:manage")


def hospital_or_404(db: Session, hospital_id: int) -> Hospital:
    hospital = db.get(Hospital, hospital_id)
    if hospital is None:
        raise HTTPException(404, "Hospital not found")
    return hospital


def staff_or_404(db: Session, user_id: int) -> User:
    staff = db.get(User, user_id)
    if staff is None or staff.hospital_id is None or staff.role_code == PATIENT:
        raise HTTPException(404, "Staff member not found")
    return staff


def hospital_out(db: Session, hospital: Hospital) -> NetworkHospitalOut:
    """A hospital with its numbers (staff, doctors, patients, shared records) and administrators."""

    def count(query) -> int:
        return db.scalar(query) or 0

    staff_count = select(func.count(User.id)).where(User.hospital_id == hospital.id,
                                                    User.role.has(Role.code != PATIENT))
    doctor_count = select(func.count(Doctor.id)).where(Doctor.hospital_id == hospital.id, Doctor.is_active.is_(True))
    patient_count = select(func.count(Patient.id)).where(Patient.hospital_id == hospital.id)
    shared_count = select(func.count(CareContext.id)).where(CareContext.hospital_id == hospital.id,
                                                            CareContext.link_status == "linked")
    stats = {
        "staff": count(staff_count),
        "active_staff": count(staff_count.where(User.is_active.is_(True))),
        "doctors": count(doctor_count),
        "patients": count(patient_count),
        "shared_records": count(shared_count),
    }

    admins_query = (select(User).join(Role)
                    .where(User.hospital_id == hospital.id, Role.code == "hospital_admin")
                    .order_by(User.username))
    admins = db.scalars(admins_query).all()

    # Every column of the hospital row, plus the stats and the administrators
    data = {}
    for column in Hospital.__table__.columns:
        data[column.name] = getattr(hospital, column.name)
    data["stats"] = stats
    data["admins"] = admins
    return NetworkHospitalOut.model_validate(data)


@router.get("/hospitals", response_model=list[NetworkHospitalOut])
def list_hospitals(_: User = Depends(network_admin), db: Session = Depends(get_db)):
    hospitals = db.scalars(select(Hospital).order_by(Hospital.id))
    return [hospital_out(db, hospital) for hospital in hospitals]


@router.get("/hospitals/{hospital_id}", response_model=NetworkHospitalOut)
def get_hospital(hospital_id: int, _: User = Depends(network_admin), db: Session = Depends(get_db)):
    return hospital_out(db, hospital_or_404(db, hospital_id))


@router.post("/hospitals", response_model=NetworkHospitalOut, status_code=201)
def create_hospital(body: NetworkHospitalCreate, request: Request,
                    user: User = Depends(network_admin), db: Session = Depends(get_db)):
    data = body.model_dump(exclude={"admin"})
    data["code"] = data["code"].upper()

    if db.scalar(select(Hospital.id).where(func.upper(Hospital.code) == data["code"])):
        raise HTTPException(409, "This hospital code is already used")

    # Without ABDM IDs, give the hospital simulated ones
    if not data["abdm_hip_id"]:
        data["abdm_hip_id"] = f"SIM_HIP_{data['code']}"
    if not data["abdm_hiu_id"]:
        data["abdm_hiu_id"] = f"SIM_HIU_{data['code']}"
    check_unique_ids(db, data, None)

    if body.admin:
        admin_username = body.admin.username.lower()
        if db.scalar(select(User.id).where(User.username == admin_username)):
            raise HTTPException(409, f"Username {admin_username} is already taken")

    hospital = Hospital(**data)
    db.add(hospital)
    db.flush()
    audit(db, user, "hospital.create", "hospital", hospital.id, {"code": hospital.code, "name": hospital.name},
          request, hospital_id=hospital.id)
    db.commit()

    if body.admin:
        admin = StaffCreate(role="hospital_admin", **body.admin.model_dump())
        create_staff_account(db, hospital.id, admin, user, request)
    return hospital_out(db, hospital)


@router.patch("/hospitals/{hospital_id}", response_model=NetworkHospitalOut)
def update_hospital(hospital_id: int, body: NetworkHospitalUpdate, request: Request,
                    user: User = Depends(network_admin), db: Session = Depends(get_db)):
    hospital = hospital_or_404(db, hospital_id)
    data = body.model_dump(exclude_unset=True)
    active = data.pop("is_active", None)

    update_hospital_profile(db, hospital, data, user, request)

    if active is not None and active != hospital.is_active:
        hospital.is_active = active
        if not active:
            # Deactivating a hospital signs out all its staff
            for staff in db.scalars(select(User).where(User.hospital_id == hospital.id)):
                revoke_tokens(staff)
        action = "hospital.activate" if active else "hospital.deactivate"
        audit(db, user, action, "hospital", hospital.id, request=request, hospital_id=hospital.id)
        db.commit()
    return hospital_out(db, hospital)


@router.get("/roles", response_model=list[RoleOut])
def list_roles(_: User = Depends(network_admin), db: Session = Depends(get_db)):
    return hospital_roles(db)


@router.get("/hospitals/{hospital_id}/staff", response_model=Page[UserOut])
def list_staff(hospital_id: int, q: str | None = None, role: RoleCode | None = None, is_active: bool | None = None,
               paging: Paging = Depends(),
               _: User = Depends(network_admin), db: Session = Depends(get_db)):
    hospital_or_404(db, hospital_id)
    return paginate(db, staff_query(hospital_id, q, role, is_active), paging)


@router.post("/hospitals/{hospital_id}/staff", response_model=UserOut, status_code=201)
def create_staff(hospital_id: int, body: StaffCreate, request: Request,
                 user: User = Depends(network_admin), db: Session = Depends(get_db)):
    hospital = hospital_or_404(db, hospital_id)
    return create_staff_account(db, hospital.id, body, user, request)


@router.patch("/staff/{user_id}", response_model=UserOut)
def update_staff(user_id: int, body: StaffUpdate, request: Request,
                 user: User = Depends(network_admin), db: Session = Depends(get_db)):
    return update_staff_account(db, staff_or_404(db, user_id), body, user, request)
