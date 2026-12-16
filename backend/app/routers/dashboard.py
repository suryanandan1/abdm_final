"""
Dashboard and audit log.

    GET /api/dashboard    -> today's numbers, recent patients and recent activity
    GET /api/audit-logs   -> the audit log of this hospital, newest first
"""
from datetime import datetime, time, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import AuditLog, Doctor, Encounter, Patient, Role, User
from app.schemas import AuditLogOut, DashboardOut, Page
from app.security import PATIENT, permissions_for, require
from app.services import Paging, paginate

router = APIRouter(tags=["dashboard"])


@router.get("/dashboard", response_model=DashboardOut)
def dashboard(user: User = Depends(require("dashboard:view")), db: Session = Depends(get_db)):
    hospital_id = user.hospital_id

    def count(model, *conditions) -> int:
        """Number of rows of `model` in this hospital that match the conditions."""
        query = select(func.count()).select_from(model).where(model.hospital_id == hospital_id, *conditions)
        return db.scalar(query)

    today = datetime.now(timezone.utc).date()
    start_of_day = datetime.combine(today, time.min)

    stats = {
        "total_patients": count(Patient),
        "patients_today": count(Patient, Patient.created_at >= start_of_day),
        "abha_verified_patients": count(Patient, Patient.abha_verified.is_(True)),
        "active_doctors": count(Doctor, Doctor.is_active.is_(True)),
        "active_staff": count(User, User.is_active.is_(True), User.role.has(Role.code != PATIENT)),
        "consultations_today": count(Encounter, Encounter.visit_at >= start_of_day, Encounter.status != "cancelled"),
    }

    # The lists are shown only to users allowed to see patients / the audit log
    permissions = permissions_for(user)

    recent_patients = []
    if "patient:read" in permissions:
        query = select(Patient).where(Patient.hospital_id == hospital_id).order_by(Patient.created_at.desc()).limit(5)
        recent_patients = db.scalars(query).all()

    recent_activity = []
    if "audit:read" in permissions:
        query = select(AuditLog).where(AuditLog.hospital_id == hospital_id).order_by(AuditLog.id.desc()).limit(10)
        recent_activity = db.scalars(query).all()

    return {"stats": stats, "recent_patients": recent_patients, "recent_activity": recent_activity}


@router.get("/audit-logs", response_model=Page[AuditLogOut])
def list_audit_logs(action: str | None = None, entity_type: str | None = None, entity_id: str | None = None,
                    user_id: int | None = None,
                    page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200),
                    user: User = Depends(require("audit:read")), db: Session = Depends(get_db)):
    query = select(AuditLog).where(AuditLog.hospital_id == user.hospital_id).order_by(AuditLog.id.desc())

    # Optional filters
    if action:
        query = query.where(AuditLog.action.startswith(action))   # "patient" matches "patient.create" etc.
    if entity_type:
        query = query.where(AuditLog.entity_type == entity_type)
    if entity_id:
        query = query.where(AuditLog.entity_id == entity_id)
    if user_id:
        query = query.where(AuditLog.user_id == user_id)

    return paginate(db, query, Paging(page, page_size))
