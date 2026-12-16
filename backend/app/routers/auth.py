"""
Signing in and out.

    POST /api/auth/login            -> username + password, returns a token
    GET  /api/auth/me               -> who am I (name, role, permissions)
    POST /api/auth/change-password  -> new password (signs out all other sessions)
    POST /api/auth/logout           -> end this session
    POST /api/auth/logout-all       -> end every session of this user

To slow down password guessing, too many failed attempts within 15 minutes block sign-in for a while.
"""
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, object_session

from app.config import settings
from app.database import get_db
from app.models import Doctor, LoginFailure, User, utcnow
from app.schemas import ChangePasswordRequest, CurrentUser, LoginRequest, TokenResponse, UserOut
from app.security import (can_sign_in, clear_session_cookies, create_session, end_session, get_session_user,
                          hash_password, needs_rehash, permissions_for, revoke_tokens, set_session_cookies,
                          verify_password)
from app.services import audit

router = APIRouter(prefix="/auth", tags=["auth"])

# Failed sign-ins allowed within WINDOW before sign-in is blocked
WINDOW = timedelta(minutes=15)
MAX_PER_ACCOUNT_AND_IP = 5    # same username from the same computer
MAX_PER_IP = 20               # any username from the same computer
MAX_PER_ACCOUNT = 50          # same username from anywhere
TOO_MANY = "Too many failed sign-in attempts. Try again in 15 minutes."

# Checked when the username does not exist, so a wrong username takes as long as a wrong password
_DUMMY_HASH = hash_password("timing-equaliser-not-a-password1")


def client_ip(request: Request) -> str:
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def is_throttled(db: Session, username: str, ip: str) -> bool:
    """True when there were too many failed sign-ins recently."""
    since = utcnow() - WINDOW
    recent = select(func.count()).select_from(LoginFailure).where(LoginFailure.created_at > since)

    same_account_and_ip = db.scalar(recent.where(LoginFailure.username == username, LoginFailure.ip_address == ip))
    if same_account_and_ip >= MAX_PER_ACCOUNT_AND_IP:
        return True

    same_ip = db.scalar(recent.where(LoginFailure.ip_address == ip))
    if same_ip >= MAX_PER_IP:
        return True

    same_account = db.scalar(recent.where(LoginFailure.username == username))
    return same_account >= MAX_PER_ACCOUNT


def note_failure(db: Session, username: str, ip: str) -> None:
    """Remember a failed sign-in (and forget the ones older than the window)."""
    db.execute(delete(LoginFailure).where(LoginFailure.created_at <= utcnow() - WINDOW))
    db.add(LoginFailure(username=username[:50], ip_address=ip[:50]))


def current_user_out(user: User) -> CurrentUser:
    """The user's details plus their hospital, permissions and doctor profile."""
    db = object_session(user)
    doctor_id = db.scalar(select(Doctor.id).where(Doctor.user_id == user.id, Doctor.is_active.is_(True)))
    hospital_name = user.hospital.name if user.hospital else None

    return CurrentUser(
        **UserOut.model_validate(user).model_dump(),
        hospital_name=hospital_name,
        permissions=sorted(permissions_for(user)),
        doctor_id=doctor_id,
        session_idle_minutes=settings.session_idle_minutes,
    )


def start_session(db: Session, user: User, response: Response) -> TokenResponse:
    """Create a session, set the cookies and return the token."""
    token = create_session(db, user)
    db.commit()
    set_session_cookies(response, token)
    return TokenResponse(access_token=token, user=current_user_out(user))


@router.post("/login", response_model=TokenResponse, responses={401: {"description": "Wrong credentials"}})
def login(body: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    username = body.username.strip().lower()
    ip = client_ip(request)

    # 1. Too many failures recently?
    if is_throttled(db, username, ip):
        raise HTTPException(429, TOO_MANY)

    # 2. Check username and password
    user = db.scalar(select(User).where(User.username == username))
    stored_hash = user.password_hash if user else _DUMMY_HASH
    password_ok = verify_password(body.password, stored_hash)

    if not password_ok or user is None:
        note_failure(db, username, ip)
        hospital_id = user.hospital_id if user else None
        audit(db, None, "auth.login_failed", "user", details={"username": body.username[:50]},
              request=request, hospital_id=hospital_id)
        db.commit()
        raise HTTPException(401, "Invalid username or password")

    # 3. Is the account (and its hospital) active?
    if not can_sign_in(user):
        raise HTTPException(403, "This account is disabled. Contact your hospital administrator.")

    # 4. Success: forget earlier failures, upgrade an old password hash, start the session
    db.execute(delete(LoginFailure).where(LoginFailure.username == username))
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(body.password)
    user.last_login_at = utcnow()
    audit(db, user, "auth.login", "user", user.id, request=request)
    return start_session(db, user, response)


@router.get("/me", response_model=CurrentUser)
def me(user: User = Depends(get_session_user)):
    return current_user_out(user)


@router.post("/change-password", response_model=TokenResponse)
def change_password(body: ChangePasswordRequest, request: Request, response: Response,
                    user: User = Depends(get_session_user), db: Session = Depends(get_db)):
    if not verify_password(body.current_password, user.password_hash):
        raise HTTPException(400, "Current password is incorrect")

    user.password_hash = hash_password(body.new_password)
    revoke_tokens(user)   # sign out everywhere ...
    audit(db, user, "auth.password_changed", "user", user.id, request=request)
    return start_session(db, user, response)   # ... and start a new session here


@router.post("/logout", status_code=204)
def logout(request: Request, response: Response, user: User = Depends(get_session_user),
           db: Session = Depends(get_db)):
    end_session(db, request.state.session_id)
    audit(db, user, "auth.logout", "user", user.id, request=request)
    db.commit()
    clear_session_cookies(response)


@router.post("/logout-all", status_code=204)
def logout_all(request: Request, response: Response, user: User = Depends(get_session_user),
               db: Session = Depends(get_db)):
    revoke_tokens(user)
    audit(db, user, "auth.logout_all", "user", user.id, request=request)
    db.commit()
    clear_session_cookies(response)
