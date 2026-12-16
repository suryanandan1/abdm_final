"""
Small helper functions shared by the API routers.

    Paging                  -> reads ?page=...&page_size=... from the URL
    audit                   -> writes one line to the audit log (who did what)
    paginate                -> runs a query and returns one page of results
    commit                  -> saves changes and reloads the object
    get_or_404              -> loads a row of *this* hospital, or answers 404
    changed_fields          -> copies new values onto an object and lists what changed
    current_doctor          -> the doctor profile linked to the signed-in user
    require_status          -> stops if a record is in the wrong state (e.g. already approved)
    get_in_status           -> get_or_404 + require_status in one call
    mark_approved           -> sets a record to "approved"
    name_similarity         -> how alike two names are (0.0 - 1.0)
    find_duplicate_patients -> patients that might be the same person
"""
import re
from difflib import SequenceMatcher

from fastapi import HTTPException, Query, Request
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.models import AuditLog, Doctor, Patient, User, utcnow


# ---------------------------------------------------------------------------
# Paging and saving
# ---------------------------------------------------------------------------

class Paging:
    """The `page` and `page_size` URL parameters used by every list endpoint.

    Use it in a route like:  paging: Paging = Depends()
    """

    def __init__(self, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100)):
        self.page = page
        self.page_size = page_size


def paginate(db: Session, query, paging: Paging) -> dict:
    """Run `query` and return one page of it, plus the total number of rows."""
    page = paging.page
    page_size = paging.page_size

    # Count all rows (ordering is not needed for counting)
    count_query = select(func.count()).select_from(query.order_by(None).subquery())
    total = db.scalar(count_query)

    # Fetch only the rows of the requested page
    skip = (page - 1) * page_size
    items = db.scalars(query.offset(skip).limit(page_size)).unique().all()

    return {"items": items, "total": total, "page": page, "page_size": page_size}


def commit(db: Session, obj):
    """Save all changes, reload `obj` from the database and return it."""
    db.commit()
    db.refresh(obj)
    return obj


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------

def audit(db: Session, user: User | None, action: str, entity_type: str | None = None,
          entity_id=None, details: dict | None = None, request: Request | None = None,
          hospital_id: int | None = None) -> None:
    """Add one entry to the audit log, for example action="patient.create".

    The entry is saved together with the next db.commit().
    """
    # Which hospital the entry belongs to: the one given, otherwise the user's hospital
    if not hospital_id:
        hospital_id = user.hospital_id if user is not None else None

    user_id = None
    if user is not None:
        user_id = user.id

    if entity_id is not None:
        entity_id = str(entity_id)

    ip_address = None
    if request is not None and request.client:
        ip_address = request.client.host

    db.add(AuditLog(
        hospital_id=hospital_id,
        user_id=user_id,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        details=details,
        ip_address=ip_address,
    ))


# ---------------------------------------------------------------------------
# Loading and updating records
# ---------------------------------------------------------------------------

def get_or_404(db: Session, model, entity_id: int, hospital_id: int):
    """Load one row by id. Rows of another hospital are treated as "not found"."""
    obj = db.get(model, entity_id)
    if obj is None or obj.hospital_id != hospital_id:
        raise HTTPException(404, f"{model.__name__} not found")
    return obj


def changed_fields(obj, data: dict) -> dict:
    """Copy the values in `data` onto `obj`.

    Returns only the fields that really changed, as {field: [old value, new value]}.
    """
    changes = {}
    for field, new_value in data.items():
        old_value = getattr(obj, field)
        if old_value == new_value:
            continue

        old_text = str(old_value) if old_value is not None else None
        new_text = str(new_value) if new_value is not None else None
        changes[field] = [old_text, new_text]
        setattr(obj, field, new_value)
    return changes


def current_doctor(db: Session, user: User) -> Doctor:
    """The active doctor profile linked to this login, or 403 if there is none."""
    query = select(Doctor).where(Doctor.user_id == user.id, Doctor.is_active.is_(True))
    doctor = db.scalar(query)
    if doctor is None:
        raise HTTPException(403, "Your account is not linked to an active doctor profile")
    return doctor


def require_status(record, *allowed: str, action: str) -> None:
    """Stop with 409 unless record.status is one of `allowed`."""
    if record.status not in allowed:
        status_text = record.status.replace("_", " ")
        raise HTTPException(409, f"Cannot {action}: record is {status_text}")


def get_in_status(db: Session, model, entity_id: int, hospital_id: int, *allowed: str, action: str):
    """Load the record (get_or_404) and check it is in one of the `allowed` states."""
    record = get_or_404(db, model, entity_id, hospital_id)
    require_status(record, *allowed, action=action)
    return record


def mark_approved(record, user: User) -> None:
    """Set a consultation, prescription or document to "approved" by `user`."""
    record.status = "approved"
    record.status_reason = None
    record.approved_by_id = user.id
    record.approved_at = utcnow()


# ---------------------------------------------------------------------------
# Duplicate patient check
# ---------------------------------------------------------------------------

def _normalize_name(name: str) -> str:
    """'Dr. Ram-Kumar ' -> 'dr ram kumar' (lower case, letters and single spaces only)."""
    letters_only = re.sub(r"[^a-z\s]", " ", name.lower())
    return " ".join(letters_only.split())


def name_similarity(a: str, b: str) -> float:
    """How similar two names are, from 0.0 (different) to 1.0 (the same).

    Also tries the words in sorted order, so "Kumar Ramesh" matches "Ramesh Kumar".
    """
    a = _normalize_name(a)
    b = _normalize_name(b)
    direct = SequenceMatcher(None, a, b).ratio()

    a_sorted = " ".join(sorted(a.split()))
    b_sorted = " ".join(sorted(b.split()))
    word_order_ignored = SequenceMatcher(None, a_sorted, b_sorted).ratio()

    return max(direct, word_order_ignored)


# "exact" duplicates are listed first, then "likely", then "possible"
LEVEL_ORDER = {"exact": 0, "likely": 1, "possible": 2}


def find_duplicate_patients(db: Session, hospital_id: int, *, full_name: str, gender: str, mobile: str,
                            year_of_birth: int | None, abha_number: str | None = None,
                            abha_address: str | None = None, exclude_id: int | None = None) -> list[dict]:
    """Patients of this hospital who might be the same person as the one being registered.

    Each result is {"patient": ..., "level": "exact" | "likely" | "possible", "reasons": [...]}.
    """
    # 1. Ask the database for anyone sharing the mobile, an ABHA id, or gender + year of birth
    conditions = [Patient.mobile == mobile]
    if abha_number:
        conditions.append(Patient.abha_number == abha_number)
    if abha_address:
        conditions.append(Patient.abha_address == abha_address)
    if year_of_birth:
        similar_age = Patient.year_of_birth.between(year_of_birth - 1, year_of_birth + 1)
        conditions.append(and_(Patient.gender == gender, similar_age))

    query = select(Patient).where(Patient.hospital_id == hospital_id, or_(*conditions))
    if exclude_id:
        query = query.where(Patient.id != exclude_id)

    # 2. Decide for each of them how sure we are that it is the same person
    candidates = []
    for patient in db.scalars(query):
        reasons = []
        level = None
        similar_name = name_similarity(patient.full_name, full_name) >= 0.85

        if abha_number and patient.abha_number == abha_number:
            reasons.append("Same ABHA number")
            level = "exact"
        if abha_address and patient.abha_address == abha_address:
            reasons.append("Same ABHA address")
            level = "exact"
        if similar_name:
            reasons.append("Similar name")
        if patient.mobile == mobile:
            reasons.append("Same mobile number")
            if similar_name and level is None:
                level = "likely"
        same_gender = patient.gender == gender
        if year_of_birth and abs(patient.year_of_birth - year_of_birth) <= 1 and same_gender:
            reasons.append("Same gender and similar year of birth")
            if similar_name and level is None:
                level = "possible"

        if level:
            candidates.append({"patient": patient, "level": level, "reasons": reasons})

    # 3. Most certain matches first
    def sort_key(candidate):
        return LEVEL_ORDER[candidate["level"]]

    return sorted(candidates, key=sort_key)
