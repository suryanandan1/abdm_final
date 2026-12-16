"""
Sign-in, passwords, roles and permissions.

    ROLES / permissions_for  -> what each role (doctor, receptionist, ...) is allowed to do
    hash_password            -> turns a password into a hash we can store safely
    verify_password          -> checks a typed password against the stored hash
    create_session           -> creates a sign-in session and its token
    get_session_user         -> finds the signed-in user for a request (or answers 401)
    require("patient:read")  -> use in a route to allow only users with that permission
"""
import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import update
from sqlalchemy.orm import Session, object_session

from app.config import settings
from app.database import get_db
from app.models import User, UserSession, utcnow


# ---------------------------------------------------------------------------
# 1. Roles and permissions
# ---------------------------------------------------------------------------

# Every permission that exists. A route asks for one of these with require("...").
ALL_PERMISSIONS = {
    "dashboard:view",
    "hospital:read", "hospital:update",
    "staff:read", "staff:manage",
    "doctor:read", "doctor:manage",
    "patient:read", "patient:create", "patient:update",
    "patient:list",  # browse the whole patient list; without it a patient can only be found by searching
    "abha:verify",
    "audit:read",
    "clinical:read", "consultation:write", "prescription:write",
    "document:read", "document:write", "document:approve",
    "fhir:read", "fhir:generate",
    "hip:read", "hip:manage", "hip:configure",
    "hiu:read", "hiu:request", "hiu:records",
    "network:manage",
    "portal:view",
}

# A hospital administrator gets everything except the network admin and patient permissions
HOSPITAL_PERMISSIONS = ALL_PERMISSIONS - {"network:manage", "portal:view"}

NETWORK_ADMIN = "network_admin"
PATIENT = "patient"

ROLES: dict[str, dict] = {
    "hospital_admin": {
        "name": "Hospital Administrator",
        "description": "Manages hospital profile, staff, doctors and has full access.",
        "permissions": HOSPITAL_PERMISSIONS,
    },
    "doctor": {
        "name": "Doctor",
        "description": "Consults patients, prescribes and approves records.",
        # patient:create -> a doctor can register a patient from their ABHA.
        # No hospital:read, doctor:read or patient:list -> a doctor searches for the patient they need.
        "permissions": {
            "dashboard:view", "patient:read", "patient:create",
            "clinical:read", "consultation:write", "prescription:write",
            "document:read", "document:write", "document:approve",
            "fhir:read", "fhir:generate",
            "hiu:read", "hiu:request", "hiu:records",
        },
    },
    "receptionist": {
        "name": "Receptionist",
        "description": "Registers, searches and updates patient demographics.",
        "permissions": {
            "dashboard:view", "hospital:read", "doctor:read",
            "patient:read", "patient:list", "patient:create", "patient:update",
        },
    },
    "health_info_staff": {
        "name": "Authorized Health Information Staff",
        "description": "Manages health identifiers (ABHA) and reviews audit trails.",
        "permissions": {
            "dashboard:view", "hospital:read", "doctor:read",
            "patient:read", "patient:list", "patient:update",
            "abha:verify", "audit:read", "clinical:read",
            "document:read", "document:write", "fhir:read", "fhir:generate",
            "hip:read", "hip:manage", "hiu:read", "hiu:request",
        },
    },
    NETWORK_ADMIN: {
        "name": "Network Administrator",
        "description": "Manages every hospital on the network (profiles, ABDM IDs, activation) and their staff "
                       "accounts. Belongs to no hospital and cannot see patient or clinical data.",
        "permissions": {"network:manage"},
    },
    PATIENT: {
        "name": "Patient",
        "description": "A patient's own sign-in with their ABHA address: sees their approved records from every "
                       "hospital that verified that ABHA address, and answers consent requests. No staff screens.",
        "permissions": {"portal:view"},
    },
}


def can_sign_in(user: User) -> bool:
    """Active account, and (for staff) the hospital is active too."""
    if not user.is_active:
        return False
    if user.hospital is None:
        # Only network admins and patients have no hospital
        return user.role.code in (NETWORK_ADMIN, PATIENT)
    return user.hospital.is_active


def permissions_for(user: User) -> set[str]:
    """The set of permissions of the user's role."""
    role = ROLES.get(user.role.code, {})
    return role.get("permissions", set())


# ---------------------------------------------------------------------------
# 2. Passwords (scrypt hashes)
#
# A stored hash looks like:  scrypt$N$r$p$<salt in hex>$<hash in hex>
# (very old hashes look like scrypt$<salt>$<hash> and used N=16384, r=8, p=1)
# ---------------------------------------------------------------------------

SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_MAX_MEMORY = 256 * 1024 * 1024


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, maxmem=SCRYPT_MAX_MEMORY)


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    n = settings.password_scrypt_n
    digest = _scrypt(password, salt, n, SCRYPT_R, SCRYPT_P)
    return f"scrypt${n}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${digest.hex()}"


def _parse_hash(stored: str):
    """Split a stored hash into (n, r, p, salt_hex, digest_hex). Returns None if it is not a valid hash."""
    parts = stored.split("$")
    if parts[0] != "scrypt":
        return None
    try:
        if len(parts) == 3:
            return 2**14, 8, 1, parts[1], parts[2]
        if len(parts) == 6:
            return int(parts[1]), int(parts[2]), int(parts[3]), parts[4], parts[5]
    except ValueError:
        pass
    return None


def verify_password(password: str, stored: str) -> bool:
    parsed = _parse_hash(stored)
    if parsed is None:
        return False
    n, r, p, salt_hex, digest_hex = parsed
    try:
        digest = _scrypt(password, bytes.fromhex(salt_hex), n, r, p)
    except ValueError:
        return False
    # compare_digest takes the same time whether the strings match or not
    return hmac.compare_digest(digest.hex(), digest_hex)


def needs_rehash(stored: str) -> bool:
    """True when the stored hash is weaker than the current settings (it is upgraded at the next sign-in)."""
    parsed = _parse_hash(stored)
    if parsed is None:
        return True
    n, r, p = parsed[0], parsed[1], parsed[2]
    return n < settings.password_scrypt_n or (r, p) != (SCRYPT_R, SCRYPT_P)


# ---------------------------------------------------------------------------
# 3. Sessions
#
# Signing in creates a row in user_sessions and a token (JWT) that names it.
# The browser app keeps the token in a cookie; Streamlit sends it as "Authorization: Bearer <token>".
# ---------------------------------------------------------------------------

SESSION_COOKIE = "abdm_session"
CSRF_COOKIE = "abdm_csrf"
CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}   # requests that only read data
TOUCH_EVERY = timedelta(seconds=60)          # how often "last seen" is updated


def create_session(db: Session, user: User) -> str:
    """Store a new session for the user and return its token."""
    now = utcnow()
    session = UserSession(
        id=secrets.token_urlsafe(32),
        user_id=user.id,
        created_at=now,
        last_seen_at=now,
        expires_at=now + timedelta(minutes=settings.jwt_expire_minutes),
    )
    db.add(session)

    payload = {
        "sub": str(user.id),           # who
        "hid": user.hospital_id,       # their hospital
        "ver": user.token_version,     # changes when all sessions are ended
        "sid": session.id,             # which session
        "exp": datetime.now(timezone.utc) + timedelta(minutes=settings.jwt_expire_minutes),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256")


def set_session_cookies(response: Response, token: str) -> None:
    max_age = settings.jwt_expire_minutes * 60
    response.set_cookie(SESSION_COOKIE, token, max_age=max_age, path="/api", httponly=True,
                        secure=settings.cookie_secure, samesite="strict")
    response.set_cookie(CSRF_COOKIE, secrets.token_urlsafe(32), max_age=max_age, path="/", httponly=False,
                        secure=settings.cookie_secure, samesite="strict")


def clear_session_cookies(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/api", secure=settings.cookie_secure, httponly=True,
                           samesite="strict")
    response.delete_cookie(CSRF_COOKIE, path="/", secure=settings.cookie_secure, samesite="strict")


def revoke_tokens(user: User) -> None:
    """End all sessions of this user (old tokens stop working)."""
    user.token_version = (user.token_version or 0) + 1
    db = object_session(user)
    if db is not None and user.id is not None:
        db.execute(
            update(UserSession)
            .where(UserSession.user_id == user.id, UserSession.revoked_at.is_(None))
            .values(revoked_at=utcnow())
        )


def end_session(db: Session, session_id: str | None) -> None:
    """End just one session (sign out on this device)."""
    if session_id:
        db.execute(
            update(UserSession)
            .where(UserSession.id == session_id, UserSession.revoked_at.is_(None))
            .values(revoked_at=utcnow())
        )


bearer_scheme = HTTPBearer(auto_error=False)


def get_session_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    """Return the signed-in user of this request, or stop with 401."""
    unauthorized = HTTPException(
        status.HTTP_401_UNAUTHORIZED, "Not authenticated or session expired",
        headers={"WWW-Authenticate": "Bearer"},
    )

    # 1. Find the token: "Authorization: Bearer ..." header first, otherwise the cookie
    if credentials:
        token = credentials.credentials
    else:
        token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise unauthorized

    # 2. A cookie sign-in that changes data must also send the CSRF token from the other cookie
    if credentials is None and request.method not in SAFE_METHODS:
        sent = request.headers.get(CSRF_HEADER, "")
        expected = request.cookies.get(CSRF_COOKIE, "")
        if not expected or not hmac.compare_digest(sent, expected):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Request blocked (missing security token). Reload the page.")

    # 3. Read the token
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"],
                             options={"require": ["exp", "sub", "ver", "sid"]})
        user = db.get(User, int(payload["sub"]))
        version = int(payload["ver"])
        session_id = str(payload["sid"])
    except (jwt.PyJWTError, KeyError, ValueError, TypeError):
        raise unauthorized

    if user is None or not can_sign_in(user) or version != user.token_version:
        raise unauthorized

    # 4. The session must exist, belong to this user, and not be ended, expired or idle for too long
    session = db.get(UserSession, session_id)
    now = utcnow()
    if session is None or session.user_id != user.id or session.revoked_at is not None:
        raise unauthorized
    if session.expires_at <= now:
        raise unauthorized
    idle_limit = session.last_seen_at + timedelta(minutes=settings.session_idle_minutes)
    if idle_limit <= now:
        raise unauthorized

    # 5. Remember that the session was used (at most once a minute)
    if now - session.last_seen_at >= TOUCH_EVERY:
        session.last_seen_at = now
        db.commit()

    request.state.session_id = session_id
    return user


def require(permission: str):
    """Use in a route:  user: User = Depends(require("patient:read"))

    Lets the request through only if the signed-in user's role has that permission.
    """
    assert permission in ALL_PERMISSIONS, permission

    def checker(user: User = Depends(get_session_user)) -> User:
        if permission not in permissions_for(user):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You do not have permission to perform this action")
        return user

    return checker
