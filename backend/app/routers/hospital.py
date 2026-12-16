"""
Hospital profile of the signed-in user's hospital.

    GET /api/hospital   -> show the profile
    PUT /api/hospital   -> change it (hospital administrator)

check_unique_ids and update_hospital_profile are also used by routers/network.py.
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Hospital, User
from app.schemas import HospitalOut, HospitalUpdate
from app.security import require
from app.services import audit, changed_fields

router = APIRouter(prefix="/hospital", tags=["hospital"])

# These IDs must be unique across all hospitals: (column name, label for error messages)
UNIQUE_IDS = [
    ("hfr_id", "HFR ID"),
    ("abdm_hip_id", "ABDM HIP ID"),
    ("abdm_hiu_id", "ABDM HIU ID"),
]


def check_unique_ids(db: Session, data: dict, hospital_id: int | None) -> None:
    """Stop with 409 if another hospital already uses one of the IDs in `data`."""
    own_id = hospital_id or 0
    for field, label in UNIQUE_IDS:
        new_value = data.get(field)
        if not new_value:
            continue
        column = getattr(Hospital, field)
        used_by_other = db.scalar(select(Hospital.id).where(column == new_value, Hospital.id != own_id))
        if used_by_other:
            raise HTTPException(409, f"This {label} is already used by another hospital")


def update_hospital_profile(db: Session, hospital: Hospital, data: dict, actor: User, request: Request) -> Hospital:
    """Save the changed fields of a hospital and write them to the audit log."""
    if "name" in data and data["name"] is None:
        raise HTTPException(422, "Hospital name is required")

    check_unique_ids(db, data, hospital.id)

    changes = changed_fields(hospital, data)
    if changes:
        audit(db, actor, "hospital.update", "hospital", hospital.id, {"changes": changes}, request,
              hospital_id=hospital.id)
        db.commit()
    return hospital


@router.get("", response_model=HospitalOut)
def get_hospital(user: User = Depends(require("hospital:read"))):
    return user.hospital


@router.put("", response_model=HospitalOut)
def update_hospital(body: HospitalUpdate, request: Request,
                    user: User = Depends(require("hospital:update")), db: Session = Depends(get_db)):
    hospital = db.get(Hospital, user.hospital_id)
    data = body.model_dump(exclude_unset=True)   # only the fields that were sent
    return update_hospital_profile(db, hospital, data, user, request)
