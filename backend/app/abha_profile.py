"""
Get a patient's basic details from ABDM with the patient's approval (like ABDM "Scan & Share" / profile share).

How it works:
  1. The hospital enters an ABHA address or ABHA number            -> create()
  2. The patient approves (or declines) in their ABHA app,
     which in this demo is the patient portal                       -> decide()
  3. The hospital registers the patient with the shared details     -> use_for_registration()

Rules:
  - No OTP/SMS is used, so the flow costs nothing to run.
  - Only a hospital with an ABDM HIP ID can ask.
  - A request expires after 10 minutes; approved details can be used once, within 30 minutes.

Simulation: ABDM's ABHA registry is hip.registry (the demo accounts). An ABHA address verified at any
hospital on this network also counts as an existing ABHA account, with the details of that registration.
"""
import re
from datetime import timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app import hip
from app.models import AbhaProfileRequest, Hospital, Patient, User, utcnow

REQUEST_TTL = timedelta(minutes=10)   # time the patient has to answer
USE_TTL = timedelta(minutes=30)       # time the hospital has to use the approved details

# The details that are shared
PROFILE_FIELDS = ("full_name", "gender", "date_of_birth", "year_of_birth", "mobile", "address_line", "city", "state",
                  "pincode", "abha_number", "abha_address")


class ProfileError(Exception):
    """A problem the user should see (the router turns it into a 422 error)."""
    pass


def parse_identifier(identifier: str) -> tuple[str, str]:
    """'Surya@ABDM' -> ('address', 'surya@abdm');  '91-1000-0000-0001' -> ('number', '91100000000001')"""
    value = identifier.strip().lower()

    if "@" in value:
        if not re.fullmatch(r"[a-z0-9][a-z0-9._]{2,49}@[a-z]+", value):
            raise ProfileError("ABHA address must look like name@abdm")
        return "address", value

    digits = re.sub(r"[\s\-]", "", value)
    if not re.fullmatch(r"\d{14}", digits):
        raise ProfileError("Enter an ABHA address (name@abdm) or a 14-digit ABHA number")
    return "number", digits


def _find_in_registry(kind: str, value: str) -> dict | None:
    """The simulated ABHA account for this address or number, or None."""
    if kind == "address":
        account = hip.registry.get(value)
        if account:
            return {**account, "abhaAddress": value}
        return None

    for address, account in hip.registry.items():
        if account.get("abhaNumber") == value:
            return {**account, "abhaAddress": address}
    return None


def lookup_account(db: Session, identifier: str) -> dict:
    """The ABHA account's details (simulated ABDM). Raises ProfileError when no ABHA account exists."""
    kind, value = parse_identifier(identifier)
    account = _find_in_registry(kind, value)

    # A patient on this network whose ABHA was verified is also a source of details (fills gaps like pincode)
    if account:
        match = Patient.abha_address == account["abhaAddress"]
    elif kind == "address":
        match = Patient.abha_address == value
    else:
        match = Patient.abha_number == value
    query = (select(Patient)
             .where(match, Patient.abha_verified.is_(True))
             .order_by(Patient.abha_verified_at.is_(None), Patient.abha_verified_at, Patient.id))
    known = db.scalar(query)

    if account is None and known is None:
        raise ProfileError(f"No ABHA account found for {value}")

    # Start with every field empty
    profile = dict.fromkeys(PROFILE_FIELDS)

    # Details from the verified registration
    if known:
        for field in PROFILE_FIELDS:
            profile[field] = getattr(known, field)
        profile["date_of_birth"] = known.date_of_birth.isoformat() if known.date_of_birth else None

    # Details from the ABHA account (these win when both have a value)
    if account:
        from_account = {
            "full_name": account.get("name"),
            "gender": account.get("gender"),
            "year_of_birth": account.get("yearOfBirth"),
            "date_of_birth": account.get("dateOfBirth"),
            "mobile": account.get("mobile"),
            "city": account.get("city"),
            "state": account.get("state"),
            "address_line": account.get("address"),
            "pincode": account.get("pincode"),
            "abha_number": account.get("abhaNumber"),
            "abha_address": account["abhaAddress"],
        }
        for field, field_value in from_account.items():
            if field_value:
                profile[field] = field_value
    return profile


def create(db: Session, user: User, identifier: str) -> AbhaProfileRequest:
    """Send the request to the patient's ABHA app. No details are stored until the patient approves."""
    hospital = db.get(Hospital, user.hospital_id)
    if not hospital or not hospital.abdm_hip_id:
        raise ProfileError("This hospital is not registered with ABDM: set its ABDM HIP ID on the Hospital profile first")

    profile = lookup_account(db, identifier)   # raises ProfileError if there is no such ABHA
    now = utcnow()
    request = AbhaProfileRequest(
        hospital_id=hospital.id,
        requested_by_id=user.id,
        abha_address=profile["abha_address"],
        method="app",
        status="pending",
        created_at=now,
        expires_at=now + REQUEST_TTL,
        message=f"Sent to {profile['abha_address']}'s ABHA app. Waiting for the patient to approve.",
    )
    db.add(request)
    db.flush()
    return request


def refresh(request: AbhaProfileRequest) -> AbhaProfileRequest:
    """Mark the request "expired" when its time is up (and forget the shared details)."""
    now = utcnow()
    if request.status in ("pending", "approved") and now > request.expires_at:
        request.status = "expired"
        if request.profile is None:
            request.message = "The request expired. Send a new one."
        else:
            request.message = "The shared details expired before the patient was registered. Send a new request."
        request.profile = None
    return request


def decide(db: Session, request: AbhaProfileRequest, approve: bool, via: str) -> AbhaProfileRequest:
    """The patient's answer."""
    refresh(request)
    if request.status != "pending":
        raise ProfileError(f"This request is {request.status}")

    request.decided_at = utcnow()

    if not approve:
        request.status = "denied"
        request.message = "The patient declined to share their details."
        return request

    request.profile = lookup_account(db, request.abha_address)
    request.status = "approved"
    request.expires_at = request.decided_at + USE_TTL
    request.message = f"The patient approved ({via}). Their ABHA details were shared with this hospital."
    return request


def existing_patient(db: Session, request: AbhaProfileRequest) -> Patient | None:
    """This hospital's own patient with the same ABHA, if any (so staff open it instead of registering again)."""
    conditions = [Patient.abha_address == request.abha_address]
    abha_number = (request.profile or {}).get("abha_number")
    if abha_number:
        conditions.append(Patient.abha_number == abha_number)

    query = select(Patient).where(Patient.hospital_id == request.hospital_id, or_(*conditions))
    return db.scalar(query)


def use_for_registration(db: Session, request_id: int, hospital_id: int, abha_address: str | None,
                         abha_number: str | None) -> AbhaProfileRequest:
    """Check that the approved details may be used to register a patient now."""
    request = db.get(AbhaProfileRequest, request_id)
    if request is None or request.hospital_id != hospital_id:
        raise ProfileError("ABHA profile request not found")

    refresh(request)
    if request.status != "approved" or not request.profile:
        raise ProfileError(f"The patient's approval cannot be used: the request is {request.status}")

    # The ABHA identity must be exactly what the patient shared
    address_changed = (abha_address or "").lower() != request.abha_address
    shared_number = request.profile.get("abha_number")
    number_changed = bool(abha_number and shared_number and abha_number != shared_number)
    if address_changed or number_changed:
        raise ProfileError("The ABHA address or number was changed after the patient shared it; "
                           "keep the shared ABHA details or send a new request")
    return request
