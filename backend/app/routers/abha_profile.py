"""
Registration desk: get a patient's basic details from ABDM after the patient approves in their ABHA app (no OTP).

    POST /api/abha-profile/requests        -> ask the patient (by ABHA address or 14-digit ABHA number)
    GET  /api/abha-profile/requests/{id}   -> has the patient answered? (the details, once approved)

The logic is in app/abha_profile.py. portal_out() is used by the patient portal (routers/portal.py).
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import abha_profile, hip
from app.database import get_db
from app.models import AbhaProfileRequest, User
from app.schemas import UTCDateTime
from app.security import require
from app.services import audit, get_or_404

router = APIRouter(prefix="/abha-profile", tags=["abha-profile"])


class ProfileRequestIn(BaseModel):
    identifier: str = Field(min_length=3, max_length=100, description="ABHA address (name@abdm) or 14-digit ABHA number")


class ExistingPatient(BaseModel):
    id: int
    patient_code: str
    full_name: str


class ProfileRequestOut(BaseModel):
    id: int
    abha_address: str
    status: str
    message: str | None
    created_at: UTCDateTime
    expires_at: UTCDateTime
    profile: dict | None = None
    existing_patient: ExistingPatient | None = None
    simulation: bool = True


def out(db: Session, request: AbhaProfileRequest) -> ProfileRequestOut:
    """What the registration desk sees. The details are shown only after the patient approved."""
    profile = None
    existing_patient = None
    if request.status == "approved":
        profile = request.profile
        # Already registered here? Then staff should open that patient instead of registering again
        existing = abha_profile.existing_patient(db, request)
        if existing:
            existing_patient = ExistingPatient(id=existing.id, patient_code=existing.patient_code,
                                               full_name=existing.full_name)

    return ProfileRequestOut(
        id=request.id,
        abha_address=request.abha_address,
        status=request.status,
        message=request.message,
        created_at=request.created_at,
        expires_at=request.expires_at,
        profile=profile,
        existing_patient=existing_patient,
        simulation=hip.MODE == "simulation",
    )


@router.post("/requests", response_model=ProfileRequestOut, status_code=201)
def create_request(body: ProfileRequestIn, request: Request, user: User = Depends(require("patient:create")),
                   db: Session = Depends(get_db)):
    if hip.MODE != "simulation":
        raise HTTPException(501, "Fetching ABHA profiles is only available in simulation mode so far")

    try:
        profile_request = abha_profile.create(db, user, body.identifier)
    except abha_profile.ProfileError as exc:
        raise HTTPException(422, str(exc))

    audit(db, user, "abha_profile.request", "abha_profile_request", profile_request.id,
          {"abha_address": profile_request.abha_address}, request)
    db.commit()
    return out(db, profile_request)


@router.get("/requests/{request_id}", response_model=ProfileRequestOut)
def get_request(request_id: int, user: User = Depends(require("patient:create")), db: Session = Depends(get_db)):
    profile_request = get_or_404(db, AbhaProfileRequest, request_id, user.hospital_id)
    abha_profile.refresh(profile_request)   # marks it expired when too old
    db.commit()
    return out(db, profile_request)


class PortalProfileRequestOut(BaseModel):
    id: int
    hospital_name: str
    requested_by: str
    status: str
    created_at: UTCDateTime
    expires_at: UTCDateTime


def portal_out(r: AbhaProfileRequest) -> dict:
    """What the patient sees in their portal: which hospital asked, and when."""
    result = PortalProfileRequestOut(
        id=r.id,
        hospital_name=r.hospital.name,
        requested_by=r.requested_by.full_name,
        status=r.status,
        created_at=r.created_at,
        expires_at=r.expires_at,
    )
    return result.model_dump()
