"""
Staff accounts of the hospital (hospital administrator).

    GET   /api/roles            -> the roles a staff member can have
    GET   /api/staff            -> list staff (search and filters)
    GET   /api/staff/{id}       -> one staff member
    POST  /api/staff            -> create an account
    PATCH /api/staff/{id}       -> change name, role, password, active ...

The helper functions are also used by routers/network.py (the network administrator).
"""
from typing import get_args

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Role, User
from app.schemas import Page, RoleOut, RoleCode, StaffCreate, StaffUpdate, UserOut
from app.security import PATIENT, ROLES, hash_password, require, revoke_tokens
from app.services import Paging, audit, changed_fields, commit, paginate

router = APIRouter(tags=["staff"])


def role_by_code(db: Session, code: str) -> Role:
    return db.scalar(select(Role).where(Role.code == code))


def hospital_roles(db: Session) -> list[RoleOut]:
    """The four hospital staff roles, with their permissions."""
    staff_role_codes = get_args(RoleCode)   # ("hospital_admin", "doctor", "receptionist", "health_info_staff")
    roles = db.scalars(select(Role).where(Role.code.in_(staff_role_codes)).order_by(Role.id))

    result = []
    for role in roles:
        permissions = sorted(ROLES[role.code]["permissions"])
        result.append(RoleOut(code=role.code, name=role.name, description=role.description, permissions=permissions))
    return result


def staff_member_or_404(db: Session, user_id: int, hospital_id: int) -> User:
    """A staff account of this hospital (patient accounts are not staff)."""
    staff = db.get(User, user_id)
    if staff is None or staff.hospital_id != hospital_id or staff.role_code == PATIENT:
        raise HTTPException(404, "User not found")
    return staff


def staff_query(hospital_id: int, q: str | None, role: str | None, is_active: bool | None):
    """The query behind the staff list, with the optional search and filters."""
    query = (select(User)
             .where(User.hospital_id == hospital_id, User.role.has(Role.code != PATIENT))
             .order_by(User.full_name))
    if q:
        like = f"%{q.strip()}%"
        query = query.where(or_(User.full_name.ilike(like), User.username.ilike(like), User.email.ilike(like)))
    if role:
        query = query.join(Role).where(Role.code == role)
    if is_active is not None:
        query = query.where(User.is_active == is_active)
    return query


def create_staff_account(db: Session, hospital_id: int, body: StaffCreate, actor: User, request: Request) -> User:
    username = body.username.lower()
    if db.scalar(select(User.id).where(User.username == username)):
        raise HTTPException(409, "Username is already taken")

    staff = User(
        hospital_id=hospital_id,
        role_id=role_by_code(db, body.role).id,
        username=username,
        password_hash=hash_password(body.password),
        full_name=body.full_name,
        email=body.email,
        phone=body.phone,
    )
    db.add(staff)
    db.flush()   # gives the new account its id

    audit(db, actor, "staff.create", "user", staff.id, {"username": username, "role": body.role}, request,
          hospital_id=hospital_id)
    return commit(db, staff)


def update_staff_account(db: Session, staff: User, body: StaffUpdate, actor: User, request: Request) -> User:
    data = body.model_dump(exclude_unset=True)   # only the fields that were sent

    if "full_name" in data and data["full_name"] is None:
        raise HTTPException(422, "Full name is required")

    # An administrator cannot lock themselves out
    if staff.id == actor.id:
        changes_own_role = "role" in data and data["role"] != staff.role_code
        deactivates_self = data.get("is_active") is False
        if changes_own_role or deactivates_self:
            raise HTTPException(400, "You cannot change your own role or deactivate your own account")

    changes = {}

    # 1. New password
    password = data.pop("password", None)
    if password:
        staff.password_hash = hash_password(password)
        changes["password"] = "reset"

    # 2. New role
    role = data.pop("role", None)
    if role and role != staff.role_code:
        changes["role"] = [staff.role_code, role]
        staff.role = role_by_code(db, role)

    # 3. The other fields (name, email, phone, is_active)
    changes.update(changed_fields(staff, data))

    # A new password, a new role or deactivation signs the user out everywhere
    if "password" in changes or "role" in changes or data.get("is_active") is False:
        revoke_tokens(staff)

    if changes:
        audit(db, actor, "staff.update", "user", staff.id, {"changes": changes}, request, hospital_id=staff.hospital_id)
        db.commit()
    return staff


@router.get("/roles", response_model=list[RoleOut])
def list_roles(_: User = Depends(require("staff:read")), db: Session = Depends(get_db)):
    return hospital_roles(db)


@router.get("/staff", response_model=Page[UserOut])
def list_staff(q: str | None = None, role: RoleCode | None = None, is_active: bool | None = None,
               paging: Paging = Depends(),
               user: User = Depends(require("staff:read")), db: Session = Depends(get_db)):
    query = staff_query(user.hospital_id, q, role, is_active)
    return paginate(db, query, paging)


@router.get("/staff/{user_id}", response_model=UserOut)
def get_staff(user_id: int, user: User = Depends(require("staff:read")), db: Session = Depends(get_db)):
    return staff_member_or_404(db, user_id, user.hospital_id)


@router.post("/staff", response_model=UserOut, status_code=201)
def create_staff(body: StaffCreate, request: Request,
                 user: User = Depends(require("staff:manage")), db: Session = Depends(get_db)):
    return create_staff_account(db, user.hospital_id, body, user, request)


@router.patch("/staff/{user_id}", response_model=UserOut)
def update_staff(user_id: int, body: StaffUpdate, request: Request,
                 user: User = Depends(require("staff:manage")), db: Session = Depends(get_db)):
    staff = staff_member_or_404(db, user_id, user.hospital_id)
    return update_staff_account(db, staff, body, user, request)
