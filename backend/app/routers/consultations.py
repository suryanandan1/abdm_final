"""
Consultations (visits), diagnoses and a patient's medical history.

    GET   /api/terminology                         -> vital signs, routes and frequencies for the forms
    GET   /api/consultations                       -> list
    POST  /api/consultations                       -> start a consultation (doctor)
    GET   /api/consultations/{id}                  -> one consultation
    PUT   /api/consultations/{id}                  -> save the form (draft only)
    POST  /api/consultations/{id}/finalize         -> approve and lock it
    POST  /api/consultations/{id}/cancel           -> cancel a draft
    PATCH /api/conditions/{id}                     -> e.g. mark a diagnosis "resolved"
    GET   /api/patients/{id}/history               -> approved consultations and prescriptions

Only the consulting doctor can change a consultation, and only while it is a draft.
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Condition, Encounter, Patient, Prescription, User, utcnow
from app.schemas import (FREQUENCIES, ROUTES, VITAL_SIGNS, ConditionOut, ConditionStatusUpdate, EncounterCreate,
                         EncounterOut, EncounterUpdate, Page, PatientHistory, ReasonRequest)
from app.security import get_session_user, require
from app.services import Paging, audit, commit, current_doctor, get_or_404, mark_approved, paginate, require_status

router = APIRouter(tags=["consultations"])


def own_draft(db: Session, user: User, encounter_id: int, action: str) -> Encounter:
    """The consultation, if the signed-in doctor is its doctor and it is still a draft."""
    encounter = get_or_404(db, Encounter, encounter_id, user.hospital_id)
    doctor = current_doctor(db, user)
    if encounter.doctor_id != doctor.id:
        raise HTTPException(403, "Only the consulting doctor can change this consultation")
    require_status(encounter, "draft", action=action)
    return encounter


@router.get("/terminology")
def terminology(_: User = Depends(get_session_user)):
    vitals = []
    for key, (label, _loinc, unit, low, high) in VITAL_SIGNS.items():
        vitals.append({"key": key, "label": label, "unit": unit, "min": low, "max": high})

    routes = []
    for key, (label, _snomed_code, _snomed_name) in ROUTES.items():
        routes.append({"key": key, "label": label})

    frequencies = []
    for key, (label, _timing) in FREQUENCIES.items():
        frequencies.append({"key": key, "label": label})

    return {"vitals": vitals, "routes": routes, "frequencies": frequencies}


@router.get("/consultations", response_model=Page[EncounterOut])
def list_consultations(patient_id: int | None = None, status: str | None = None, mine: bool = False,
                       paging: Paging = Depends(),
                       user: User = Depends(require("clinical:read")), db: Session = Depends(get_db)):
    query = select(Encounter).where(Encounter.hospital_id == user.hospital_id).order_by(Encounter.visit_at.desc())
    if patient_id:
        query = query.where(Encounter.patient_id == patient_id)
    if status:
        query = query.where(Encounter.status == status)
    if mine:
        doctor = current_doctor(db, user)
        query = query.where(Encounter.doctor_id == doctor.id)
    return paginate(db, query, paging)


@router.post("/consultations", response_model=EncounterOut, status_code=201)
def start_consultation(body: EncounterCreate, request: Request,
                       user: User = Depends(require("consultation:write")), db: Session = Depends(get_db)):
    doctor = current_doctor(db, user)
    patient = get_or_404(db, Patient, body.patient_id, user.hospital_id)

    encounter = Encounter(
        hospital_id=user.hospital_id,
        patient_id=patient.id,
        doctor_id=doctor.id,
        visit_at=body.visit_at or utcnow(),
        created_by_id=user.id,
    )
    db.add(encounter)
    db.flush()

    audit(db, user, "consultation.create", "consultation", encounter.id, {"patient_id": patient.id}, request)
    db.commit()
    return encounter


@router.get("/consultations/{encounter_id}", response_model=EncounterOut)
def get_consultation(encounter_id: int, request: Request,
                     user: User = Depends(require("clinical:read")), db: Session = Depends(get_db)):
    encounter = get_or_404(db, Encounter, encounter_id, user.hospital_id)
    audit(db, user, "consultation.view", "consultation", encounter.id, request=request)
    db.commit()
    return encounter


@router.put("/consultations/{encounter_id}", response_model=EncounterOut)
def save_consultation(encounter_id: int, body: EncounterUpdate, request: Request,
                      user: User = Depends(require("consultation:write")), db: Session = Depends(get_db)):
    encounter = own_draft(db, user, encounter_id, "edit consultation")

    # 1. Copy the sent fields onto the consultation (an empty visit time keeps the old one)
    data = body.model_dump(exclude_unset=True, exclude={"diagnoses"})
    if "visit_at" in data and data["visit_at"] is None:
        data.pop("visit_at")
    for field, value in data.items():
        setattr(encounter, field, value)

    # 2. Diagnoses: the sent list replaces the old one
    if body.diagnoses is not None:
        new_conditions = []
        for diagnosis in body.diagnoses:
            new_conditions.append(Condition(patient_id=encounter.patient_id, **diagnosis.model_dump()))
        encounter.conditions = new_conditions

    audit(db, user, "consultation.update", "consultation", encounter.id,
          {"fields": sorted(body.model_fields_set)}, request)
    return commit(db, encounter)


@router.post("/consultations/{encounter_id}/finalize", response_model=EncounterOut)
def finalize_consultation(encounter_id: int, request: Request,
                          user: User = Depends(require("consultation:write")), db: Session = Depends(get_db)):
    encounter = own_draft(db, user, encounter_id, "finalize consultation")
    if not encounter.chief_complaint:
        raise HTTPException(422, "Chief complaint is required before finalizing")

    mark_approved(encounter, user)
    audit(db, user, "consultation.finalize", "consultation", encounter.id,
          {"diagnoses": len(encounter.conditions)}, request)
    db.commit()
    return encounter


@router.post("/consultations/{encounter_id}/cancel", response_model=EncounterOut)
def cancel_consultation(encounter_id: int, body: ReasonRequest, request: Request,
                        user: User = Depends(require("consultation:write")), db: Session = Depends(get_db)):
    encounter = own_draft(db, user, encounter_id, "cancel consultation")
    encounter.status = "cancelled"
    encounter.status_reason = body.reason
    audit(db, user, "consultation.cancel", "consultation", encounter.id, {"reason": body.reason}, request)
    db.commit()
    return encounter


@router.patch("/conditions/{condition_id}", response_model=ConditionOut)
def update_condition_status(condition_id: int, body: ConditionStatusUpdate, request: Request,
                            user: User = Depends(require("consultation:write")), db: Session = Depends(get_db)):
    current_doctor(db, user)   # only doctors

    condition = db.get(Condition, condition_id)
    if condition is None or condition.encounter.hospital_id != user.hospital_id:
        raise HTTPException(404, "Condition not found")

    old_status = condition.clinical_status
    condition.clinical_status = body.clinical_status
    audit(db, user, "condition.status_change", "condition", condition.id,
          {"changes": {"clinical_status": [old_status, body.clinical_status]}}, request)
    db.commit()
    return condition


@router.get("/patients/{patient_id}/history", response_model=PatientHistory)
def patient_history(patient_id: int, request: Request,
                    user: User = Depends(require("clinical:read")), db: Session = Depends(get_db)):
    patient = get_or_404(db, Patient, patient_id, user.hospital_id)

    # Only approved (finalized) records are part of the history
    consultations_query = (select(Encounter)
                           .where(Encounter.patient_id == patient.id, Encounter.status == "approved")
                           .order_by(Encounter.visit_at.desc()))
    consultations = db.scalars(consultations_query).all()

    prescriptions_query = (select(Prescription)
                           .where(Prescription.patient_id == patient.id, Prescription.status == "approved")
                           .order_by(Prescription.prescription_date.desc(), Prescription.id.desc()))
    prescriptions = db.scalars(prescriptions_query).all()

    # Diagnoses that are still active
    active_conditions = []
    for encounter in consultations:
        for condition in encounter.conditions:
            if condition.clinical_status in ("active", "recurrence"):
                active_conditions.append(condition)

    audit(db, user, "patient.history_view", "patient", patient.id, request=request)
    db.commit()
    return {"patient": patient, "active_conditions": active_conditions, "consultations": consultations,
            "prescriptions": prescriptions}
