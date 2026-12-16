"""
The database tables.

Each class below is one table. Each `Mapped[...] = mapped_column(...)` line is one column, and each
`relationship()` line lets you go from one row to a related row (for example `encounter.patient`).

Main tables:
    Hospital, Role, User, UserSession, LoginFailure  -> hospitals, staff accounts and sign-ins
    Doctor, Patient                                   -> people
    Encounter (consultation), Condition (diagnosis),
    Prescription, PrescriptionItem, ClinicalDocument  -> clinical records
    FhirRecord                                        -> FHIR version of an approved record
    HipPatientLink, CareContext, HipConsent           -> sharing our records through ABDM (HIP)
    HiuConsentRequest, HiuConsentArtefact,
    HiuDataRequest, RetrievedRecord                   -> getting records from other hospitals (HIU)
    AbhaProfileRequest                                -> fetching a patient's details from their ABHA
    AuditLog                                          -> who did what, and when

Important: if you change a column here you also need a database migration
(see backend/migrations and the README).
"""
from datetime import date, datetime, timezone

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, declared_attr, mapped_column, relationship

from app.database import Base


def utcnow() -> datetime:
    """The current time in UTC, without time zone info (that is how times are stored in the database)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def today_utc() -> date:
    """Today's date in UTC."""
    return utcnow().date()


# ===========================================================================
# Hospitals, staff accounts and sign-in
# ===========================================================================


class Hospital(Base):
    """A hospital on the network. abdm_hip_id / abdm_hiu_id are its ABDM identities."""
    __tablename__ = "hospitals"
    __table_args__ = (Index("uq_hospitals_abdm_hip_id", "abdm_hip_id", unique=True),
                      Index("uq_hospitals_abdm_hiu_id", "abdm_hiu_id", unique=True))

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    code: Mapped[str] = mapped_column(String(20), unique=True)
    hfr_id: Mapped[str | None] = mapped_column(String(50), unique=True)
    abdm_hip_id: Mapped[str | None] = mapped_column(String(50))
    abdm_hiu_id: Mapped[str | None] = mapped_column(String(50))
    facility_type: Mapped[str | None] = mapped_column(String(100))
    address: Mapped[str | None] = mapped_column(String(300))
    city: Mapped[str | None] = mapped_column(String(100))
    state: Mapped[str | None] = mapped_column(String(100))
    pincode: Mapped[str | None] = mapped_column(String(6))
    phone: Mapped[str | None] = mapped_column(String(20))
    email: Mapped[str | None] = mapped_column(String(200))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Role(Base):
    """A role such as doctor or receptionist. The permissions of each role are in security.py (ROLES)."""
    __tablename__ = "roles"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(50), unique=True)
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str | None] = mapped_column(String(300))


class User(Base):
    """A sign-in account: hospital staff, a network administrator (no hospital) or a patient (no hospital)."""
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    hospital_id: Mapped[int | None] = mapped_column(ForeignKey("hospitals.id"), index=True)
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id"))
    username: Mapped[str] = mapped_column(String(50), unique=True)
    password_hash: Mapped[str] = mapped_column(String(300))
    full_name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str | None] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(20))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    token_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    hospital: Mapped[Hospital | None] = relationship(lazy="joined")
    role: Mapped[Role] = relationship(lazy="joined")

    @property
    def role_code(self) -> str:
        return self.role.code

    @property
    def role_name(self) -> str:
        return self.role.name


class UserSession(Base):
    """One sign-in (one browser or device). Signing out sets revoked_at."""
    __tablename__ = "user_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)


class LoginFailure(Base):
    """A failed sign-in attempt, used to block password guessing for 15 minutes."""
    __tablename__ = "login_failures"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(50), index=True)
    ip_address: Mapped[str] = mapped_column(String(50), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


# ===========================================================================
# People
# ===========================================================================

class Doctor(Base):
    """A doctor of a hospital. user_id links the doctor to their staff sign-in account."""
    __tablename__ = "doctors"
    __table_args__ = (UniqueConstraint("hospital_id", "registration_number"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    hospital_id: Mapped[int] = mapped_column(ForeignKey("hospitals.id"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), unique=True)
    full_name: Mapped[str] = mapped_column(String(200))
    registration_number: Mapped[str] = mapped_column(String(50))
    hpr_id: Mapped[str | None] = mapped_column(String(50))
    specialization: Mapped[str | None] = mapped_column(String(100))
    qualification: Mapped[str | None] = mapped_column(String(200))
    department: Mapped[str | None] = mapped_column(String(100))
    phone: Mapped[str | None] = mapped_column(String(20))
    email: Mapped[str | None] = mapped_column(String(200))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    user: Mapped[User | None] = relationship()

    @property
    def username(self) -> str | None:
        return self.user.username if self.user else None


class Patient(Base):
    """A patient registered at one hospital. The same person at two hospitals is two rows."""
    __tablename__ = "patients"
    __table_args__ = (
        UniqueConstraint("hospital_id", "abha_number"),
        UniqueConstraint("hospital_id", "abha_address"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    hospital_id: Mapped[int] = mapped_column(ForeignKey("hospitals.id"), index=True)
    patient_code: Mapped[str] = mapped_column(String(30), unique=True)
    full_name: Mapped[str] = mapped_column(String(200), index=True)
    date_of_birth: Mapped[date | None] = mapped_column(Date)
    year_of_birth: Mapped[int] = mapped_column(Integer)
    gender: Mapped[str] = mapped_column(String(1))
    mobile: Mapped[str] = mapped_column(String(10), index=True)
    address_line: Mapped[str | None] = mapped_column(String(300))
    city: Mapped[str | None] = mapped_column(String(100))
    state: Mapped[str | None] = mapped_column(String(100))
    pincode: Mapped[str | None] = mapped_column(String(6))

    abha_number: Mapped[str | None] = mapped_column(String(14))
    abha_address: Mapped[str | None] = mapped_column(String(100))
    abha_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    abha_verified_at: Mapped[datetime | None] = mapped_column(DateTime)
    abha_verified_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    abha_verification_method: Mapped[str | None] = mapped_column(String(50))

    emergency_contact_name: Mapped[str | None] = mapped_column(String(200))
    emergency_contact_phone: Mapped[str | None] = mapped_column(String(10))
    emergency_contact_relation: Mapped[str | None] = mapped_column(String(50))

    registered_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    registered_by: Mapped[User | None] = relationship(foreign_keys=[registered_by_id])
    abha_verified_by: Mapped[User | None] = relationship(foreign_keys=[abha_verified_by_id])

    @property
    def registered_by_name(self) -> str | None:
        return self.registered_by.full_name if self.registered_by else None

    @property
    def abha_verified_by_name(self) -> str | None:
        return self.abha_verified_by.full_name if self.abha_verified_by else None


# ===========================================================================
# Audit log
# ===========================================================================

class AuditLog(Base):
    """One audit entry: who did what (action), on which record (entity), and when."""
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    hospital_id: Mapped[int | None] = mapped_column(ForeignKey("hospitals.id"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str] = mapped_column(String(50), index=True)
    entity_type: Mapped[str | None] = mapped_column(String(50))
    entity_id: Mapped[str | None] = mapped_column(String(50))
    details: Mapped[dict | None] = mapped_column(JSON)
    ip_address: Mapped[str | None] = mapped_column(String(50))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)

    user: Mapped[User | None] = relationship()

    @property
    def user_name(self) -> str | None:
        return self.user.full_name if self.user else None


# ===========================================================================
# Clinical records
# ===========================================================================

class ClinicalRecord:
    """Columns shared by Encounter, Prescription and ClinicalDocument (a "mixin", not a table itself).

    status goes: draft -> pending_approval -> approved   (or rejected / cancelled)
    """
    status: Mapped[str] = mapped_column(String(20), default="draft", index=True)
    status_reason: Mapped[str | None] = mapped_column(String(300))
    created_by_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    approved_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    # declared_attr: each table that uses this mixin gets its own copy of these relationships
    @declared_attr
    def created_by(cls) -> Mapped[User]:
        return relationship(foreign_keys=f"{cls.__name__}.created_by_id")

    @declared_attr
    def approved_by(cls) -> Mapped[User | None]:
        return relationship(foreign_keys=f"{cls.__name__}.approved_by_id")

    @property
    def created_by_name(self) -> str:
        return self.created_by.full_name

    @property
    def approved_by_name(self) -> str | None:
        return self.approved_by.full_name if self.approved_by else None


class Encounter(ClinicalRecord, Base):
    """A consultation (visit): complaint, findings, vitals, plan and diagnoses."""
    __tablename__ = "encounters"

    id: Mapped[int] = mapped_column(primary_key=True)
    hospital_id: Mapped[int] = mapped_column(ForeignKey("hospitals.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    doctor_id: Mapped[int] = mapped_column(ForeignKey("doctors.id"), index=True)
    visit_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    chief_complaint: Mapped[str | None] = mapped_column(Text)
    history_present_illness: Mapped[str | None] = mapped_column(Text)
    clinical_findings: Mapped[str | None] = mapped_column(Text)
    vitals: Mapped[dict | None] = mapped_column(JSON)
    treatment_plan: Mapped[str | None] = mapped_column(Text)
    follow_up_instructions: Mapped[str | None] = mapped_column(Text)
    follow_up_date: Mapped[date | None] = mapped_column(Date)
    doctor_notes: Mapped[str | None] = mapped_column(Text)

    patient: Mapped[Patient] = relationship()
    doctor: Mapped[Doctor] = relationship()
    conditions: Mapped[list["Condition"]] = relationship(
        back_populates="encounter", cascade="all, delete-orphan", order_by="Condition.id")


class Condition(Base):
    """A diagnosis made during a consultation (with an optional ICD-10 code)."""
    __tablename__ = "conditions"

    id: Mapped[int] = mapped_column(primary_key=True)
    encounter_id: Mapped[int] = mapped_column(ForeignKey("encounters.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    display: Mapped[str] = mapped_column(String(300))
    code: Mapped[str | None] = mapped_column(String(20))
    clinical_status: Mapped[str] = mapped_column(String(20), default="active")
    verification_status: Mapped[str] = mapped_column(String(20), default="provisional")
    onset_date: Mapped[date | None] = mapped_column(Date)
    note: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    encounter: Mapped[Encounter] = relationship(back_populates="conditions")


class Prescription(ClinicalRecord, Base):
    """A prescription written during a consultation. Its medicines are PrescriptionItem rows."""
    __tablename__ = "prescriptions"

    id: Mapped[int] = mapped_column(primary_key=True)
    hospital_id: Mapped[int] = mapped_column(ForeignKey("hospitals.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    encounter_id: Mapped[int] = mapped_column(ForeignKey("encounters.id"), index=True)
    doctor_id: Mapped[int] = mapped_column(ForeignKey("doctors.id"))
    prescription_date: Mapped[date] = mapped_column(Date, default=today_utc)
    notes: Mapped[str | None] = mapped_column(Text)

    patient: Mapped[Patient] = relationship()
    doctor: Mapped[Doctor] = relationship()
    encounter: Mapped[Encounter] = relationship()
    items: Mapped[list["PrescriptionItem"]] = relationship(cascade="all, delete-orphan", order_by="PrescriptionItem.id")


class PrescriptionItem(Base):
    """One medicine on a prescription."""
    __tablename__ = "prescription_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    prescription_id: Mapped[int] = mapped_column(ForeignKey("prescriptions.id"), index=True)
    medicine_name: Mapped[str] = mapped_column(String(200))
    dosage: Mapped[str] = mapped_column(String(100))
    route: Mapped[str] = mapped_column(String(30))
    frequency: Mapped[str] = mapped_column(String(30))
    duration_days: Mapped[int] = mapped_column(Integer)
    quantity: Mapped[int | None] = mapped_column(Integer)
    instructions: Mapped[str | None] = mapped_column(String(300))


class ClinicalDocument(ClinicalRecord, Base):
    """An uploaded document (PDF, scan, photo, DOCX, TXT) with the fields read from it by OCR."""
    __tablename__ = "clinical_documents"

    id: Mapped[int] = mapped_column(primary_key=True)
    hospital_id: Mapped[int] = mapped_column(ForeignKey("hospitals.id"), index=True)
    patient_id: Mapped[int | None] = mapped_column(ForeignKey("patients.id"), index=True)
    author_doctor_id: Mapped[int | None] = mapped_column(ForeignKey("doctors.id"))
    approved_by_doctor_id: Mapped[int | None] = mapped_column(ForeignKey("doctors.id"))
    document_type: Mapped[str] = mapped_column(String(30), default="other")
    file_name: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(100))
    file_size: Mapped[int] = mapped_column(Integer)
    storage_name: Mapped[str] = mapped_column(String(100))
    text: Mapped[str | None] = mapped_column(Text)
    extraction_status: Mapped[str] = mapped_column(String(20), default="pending")
    extraction_error: Mapped[str | None] = mapped_column(String(500))
    ai_model: Mapped[str | None] = mapped_column(String(50))
    ai_output: Mapped[dict | None] = mapped_column(JSON)
    data: Mapped[dict | None] = mapped_column(JSON)

    patient: Mapped[Patient | None] = relationship()
    author_doctor: Mapped[Doctor | None] = relationship(foreign_keys=[author_doctor_id])
    approved_by_doctor: Mapped[Doctor | None] = relationship(foreign_keys=[approved_by_doctor_id])


# ===========================================================================
# FHIR and ABDM sharing (HIP = we share our records)
# ===========================================================================

class FhirRecord(Base):
    """The FHIR bundle made from an approved consultation, prescription or document."""
    __tablename__ = "fhir_records"
    __table_args__ = (UniqueConstraint("source_type", "source_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    hospital_id: Mapped[int] = mapped_column(ForeignKey("hospitals.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    source_type: Mapped[str] = mapped_column(String(20))
    source_id: Mapped[int] = mapped_column(Integer)
    record_type: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(200))
    version: Mapped[int] = mapped_column(Integer, default=1)
    bundle: Mapped[dict] = mapped_column(JSON)
    prechecks: Mapped[list] = mapped_column(JSON, default=list)
    validation_status: Mapped[str] = mapped_column(String(20), default="not_validated")
    validation_issues: Mapped[list | None] = mapped_column(JSON)
    validator: Mapped[str | None] = mapped_column(String(200))
    validated_at: Mapped[datetime | None] = mapped_column(DateTime)
    generated_by_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    generated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    patient: Mapped[Patient] = relationship()

    @property
    def hip_eligible(self) -> bool:
        """Only records that passed the HL7 validator may be shared."""
        return self.validation_status == "valid"


class HipPatientLink(Base):
    """The result of verifying a patient's ABHA address with ABDM (needed before sharing records)."""
    __tablename__ = "hip_patient_links"

    id: Mapped[int] = mapped_column(primary_key=True)
    hospital_id: Mapped[int] = mapped_column(ForeignKey("hospitals.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), unique=True)
    abha_address: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    message: Mapped[str | None] = mapped_column(String(500))
    request_id: Mapped[str | None] = mapped_column(String(50), index=True)
    link_token: Mapped[str | None] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(String(20))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    patient: Mapped[Patient] = relationship()


class CareContext(Base):
    """One of our FHIR records offered to ABDM for sharing (linked to the patient's ABHA address)."""
    __tablename__ = "care_contexts"

    id: Mapped[int] = mapped_column(primary_key=True)
    hospital_id: Mapped[int] = mapped_column(ForeignKey("hospitals.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    fhir_record_id: Mapped[int] = mapped_column(ForeignKey("fhir_records.id"), unique=True)
    reference: Mapped[str] = mapped_column(String(50), unique=True)
    display: Mapped[str] = mapped_column(String(200))
    hi_type: Mapped[str] = mapped_column(String(30))
    record_date: Mapped[datetime] = mapped_column(DateTime)
    link_status: Mapped[str] = mapped_column(String(20), default="not_linked")
    linked_abha_address: Mapped[str | None] = mapped_column(String(100))
    link_method: Mapped[str | None] = mapped_column(String(30))
    linked_at: Mapped[datetime | None] = mapped_column(DateTime)
    request_id: Mapped[str | None] = mapped_column(String(50), index=True)
    message: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    fhir_record: Mapped[FhirRecord] = relationship()


class HipConsent(Base):
    """A consent received from ABDM that allows another hospital to receive our records."""
    __tablename__ = "hip_consents"

    id: Mapped[int] = mapped_column(primary_key=True)
    hospital_id: Mapped[int] = mapped_column(ForeignKey("hospitals.id"), index=True)
    consent_id: Mapped[str] = mapped_column(String(50), unique=True)
    patient_id: Mapped[int | None] = mapped_column(ForeignKey("patients.id"))
    abha_address: Mapped[str | None] = mapped_column(String(100))
    hiu_id: Mapped[str | None] = mapped_column(String(100))
    purpose: Mapped[str | None] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20))
    status_reason: Mapped[str | None] = mapped_column(String(500))
    hi_types: Mapped[list] = mapped_column(JSON, default=list)
    care_contexts: Mapped[list] = mapped_column(JSON, default=list)
    date_from: Mapped[datetime | None] = mapped_column(DateTime)
    date_to: Mapped[datetime | None] = mapped_column(DateTime)
    data_erase_at: Mapped[datetime | None] = mapped_column(DateTime)
    artefact: Mapped[dict | None] = mapped_column(JSON)
    mode: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    patient: Mapped[Patient | None] = relationship()


# ===========================================================================
# ABDM receiving (HIU = we receive records from other hospitals)
# ===========================================================================

class HiuConsentRequest(Base):
    """Our request to see a patient's records from other hospitals. The patient grants or denies it."""
    __tablename__ = "hiu_consent_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    hospital_id: Mapped[int] = mapped_column(ForeignKey("hospitals.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    requested_by_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    requester_doctor_id: Mapped[int] = mapped_column(ForeignKey("doctors.id"))
    abha_address: Mapped[str] = mapped_column(String(100))
    purpose_code: Mapped[str] = mapped_column(String(20))
    hi_types: Mapped[list] = mapped_column(JSON)
    date_from: Mapped[datetime] = mapped_column(DateTime)
    date_to: Mapped[datetime] = mapped_column(DateTime)
    data_erase_at: Mapped[datetime] = mapped_column(DateTime)
    reason: Mapped[str | None] = mapped_column(String(500))
    ai_suggestion: Mapped[dict | None] = mapped_column(JSON)
    request_id: Mapped[str | None] = mapped_column(String(50), index=True)
    consent_request_id: Mapped[str | None] = mapped_column(String(50), index=True)
    status: Mapped[str] = mapped_column(String(20), default="requested", index=True)
    status_message: Mapped[str | None] = mapped_column(String(500))
    mode: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    hospital: Mapped[Hospital] = relationship()
    patient: Mapped[Patient] = relationship()
    requester_doctor: Mapped[Doctor] = relationship()
    artefacts: Mapped[list["HiuConsentArtefact"]] = relationship(back_populates="consent_request",
                                                                 order_by="HiuConsentArtefact.id")


class HiuConsentArtefact(Base):
    """The patient's consent for one other hospital (one per hospital that holds records)."""
    __tablename__ = "hiu_consent_artefacts"

    id: Mapped[int] = mapped_column(primary_key=True)
    consent_request_id: Mapped[int] = mapped_column(ForeignKey("hiu_consent_requests.id"), index=True)
    artefact_id: Mapped[str] = mapped_column(String(50), unique=True)
    status: Mapped[str] = mapped_column(String(20), default="notified")
    status_message: Mapped[str | None] = mapped_column(String(500))
    fetch_request_id: Mapped[str | None] = mapped_column(String(50), index=True)
    hip_id: Mapped[str | None] = mapped_column(String(100))
    hi_types: Mapped[list | None] = mapped_column(JSON)
    care_contexts: Mapped[list | None] = mapped_column(JSON)
    date_from: Mapped[datetime | None] = mapped_column(DateTime)
    date_to: Mapped[datetime | None] = mapped_column(DateTime)
    data_erase_at: Mapped[datetime | None] = mapped_column(DateTime)
    detail: Mapped[dict | None] = mapped_column(JSON)
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime)

    consent_request: Mapped[HiuConsentRequest] = relationship(back_populates="artefacts")


class HiuDataRequest(Base):
    """Our request for the records covered by one consent artefact, and the result of the transfer."""
    __tablename__ = "hiu_data_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    artefact_id: Mapped[int] = mapped_column(ForeignKey("hiu_consent_artefacts.id"), index=True)
    request_id: Mapped[str] = mapped_column(String(50), index=True)
    transaction_id: Mapped[str | None] = mapped_column(String(50), index=True)
    push_token: Mapped[str] = mapped_column(String(64), unique=True)
    key_material: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="requested")
    status_message: Mapped[str | None] = mapped_column(String(500))
    pages_expected: Mapped[int | None] = mapped_column(Integer)
    pages_received: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    artefact: Mapped[HiuConsentArtefact] = relationship()


class RetrievedRecord(Base):
    """A record received from another hospital. `content` is stored encrypted (sealed)."""
    __tablename__ = "retrieved_records"

    id: Mapped[int] = mapped_column(primary_key=True)
    hospital_id: Mapped[int] = mapped_column(ForeignKey("hospitals.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    data_request_id: Mapped[int] = mapped_column(ForeignKey("hiu_data_requests.id"))
    consent_artefact_id: Mapped[str] = mapped_column(String(50), index=True)
    source_hip_id: Mapped[str | None] = mapped_column(String(100))
    source_name: Mapped[str | None] = mapped_column(String(200))
    care_context_reference: Mapped[str] = mapped_column(String(100))
    record_type: Mapped[str | None] = mapped_column(String(50))
    category: Mapped[str] = mapped_column(String(50))
    record_date: Mapped[datetime | None] = mapped_column(DateTime)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    content: Mapped[str] = mapped_column(Text)
    checksum_ok: Mapped[bool] = mapped_column(Boolean)
    validation_status: Mapped[str] = mapped_column(String(20), default="not_validated")
    validation_issues: Mapped[list | None] = mapped_column(JSON)
    erase_at: Mapped[datetime] = mapped_column(DateTime)
    mode: Mapped[str] = mapped_column(String(20))

    patient: Mapped[Patient] = relationship()


# ===========================================================================
# Registering a patient from their ABHA profile
# ===========================================================================

class AbhaProfileRequest(Base):
    """A hospital asking ABDM for a patient's basic details (ABHA profile); the patient approves in the ABHA app
    (no OTP). The profile is stored only after approval and can be used once, to register the patient."""
    __tablename__ = "abha_profile_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    hospital_id: Mapped[int] = mapped_column(ForeignKey("hospitals.id"), index=True)
    requested_by_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    abha_address: Mapped[str] = mapped_column(String(100), index=True)
    method: Mapped[str] = mapped_column(String(10), default="app")  # approval in the patient's ABHA app
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|approved|denied|expired|used
    profile: Mapped[dict | None] = mapped_column(JSON)
    message: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    used_by_patient_id: Mapped[int | None] = mapped_column(ForeignKey("patients.id"))

    hospital: Mapped[Hospital] = relationship()
    requested_by: Mapped[User] = relationship()
