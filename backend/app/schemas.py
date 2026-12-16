"""
Request and response models of the API (Pydantic), with the checks on what users type in.

    *In / *Create / *Update classes -> what the API accepts (request bodies)
    *Out / *Summary classes         -> what the API sends back (responses)

Many fields use small reusable "types" defined at the top, for example:
    Mobile      -> cleans "+91 98765-43210" into "9876543210" and checks it
    OptStr      -> an optional text where "" or "   " becomes None
    OptEmail    -> an optional e-mail address, checked only when filled in
"""
import re
from datetime import date, datetime, timezone
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, create_model, model_validator


# ===========================================================================
# 1. Cleaning and checking functions
#    Each one gets the value the user typed and returns the cleaned value,
#    or raises ValueError with a message the user will see.
# ===========================================================================

def _blank_to_none(value):
    """'' and '   ' become None; other text is trimmed; anything else is returned unchanged."""
    if isinstance(value, str):
        return value.strip() or None
    return value


def _mobile_digits(value: str) -> str:
    """'+91 98765-43210' -> '9876543210': drop spaces, dashes, brackets and a +91, 91 or 0 in front."""
    digits = re.sub(r"[\s\-()]", "", value)
    if len(digits) > 10:
        digits = re.sub(r"^(\+91|91|0)", "", digits)
    return digits


def normalize_mobile(value: str) -> str:
    value = _mobile_digits(value)
    if not re.fullmatch(r"[6-9]\d{9}", value):
        raise ValueError("Enter a valid 10-digit Indian mobile number")
    return value


def normalize_abha_number(value: str) -> str:
    """'91-1234-5678-9012' -> '91123456789012'"""
    value = re.sub(r"[\s\-]", "", value)
    if not re.fullmatch(r"\d{14}", value):
        raise ValueError("ABHA number must have 14 digits (e.g. 91-1234-5678-9012)")
    return value


def normalize_abha_address(value: str) -> str:
    value = value.lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9._]{2,49}@[a-z]+", value):
        raise ValueError("ABHA address must look like name@abdm")
    return value


def check_email(value: str) -> str:
    value = value.lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
        raise ValueError("Enter a valid email address")
    return value


def check_pincode(value: str) -> str:
    if not re.fullmatch(r"[1-9]\d{5}", value):
        raise ValueError("Pincode must be 6 digits")
    return value


def _check_password(value: str) -> str:
    has_letter = re.search(r"[A-Za-z]", value)
    has_digit = re.search(r"\d", value)
    if len(value) < 8 or not has_letter or not has_digit:
        raise ValueError("Password must be at least 8 characters and contain letters and digits")
    return value


# Optional fields are only checked when they are filled in
def _optional_mobile(value):
    if not value:
        return value
    return normalize_mobile(value)


def _optional_email(value):
    if not value:
        return value
    return check_email(value)


def _optional_pincode(value):
    if not value:
        return value
    return check_pincode(value)


def _optional_abha_number(value):
    if not value:
        return value
    return normalize_abha_number(value)


def _optional_abha_address(value):
    if not value:
        return value
    return normalize_abha_address(value)


def _assume_utc(value: datetime) -> datetime:
    """Times stored without a time zone are UTC: add the time zone so the API shows it."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _clean_icd10_code(value):
    """' j02.9 ' -> 'J02.9'; an empty code becomes None."""
    if isinstance(value, str):
        return _blank_to_none(value.upper())
    return value


# ===========================================================================
# 2. Reusable field types
#    Annotated[type, check1, check2] = "a value of this type that goes through these checks"
# ===========================================================================

Blank = BeforeValidator(_blank_to_none)  # "" and "   " become None

OptStr = Annotated[str | None, Blank]
OptText = Annotated[Annotated[str, Field(max_length=5000)] | None, Blank]
OptPhone = Annotated[Annotated[str, Field(max_length=20)] | None, Blank]
OptMobile = Annotated[str | None, Blank, AfterValidator(_optional_mobile)]
OptEmail = Annotated[str | None, Blank, AfterValidator(_optional_email)]
OptPincode = Annotated[str | None, Blank, AfterValidator(_optional_pincode)]
OptAbhaNumber = Annotated[str | None, Blank, AfterValidator(_optional_abha_number)]
OptAbhaAddress = Annotated[str | None, Blank, AfterValidator(_optional_abha_address)]

Name = Annotated[str, Blank, Field(min_length=2, max_length=200)]
Username = Annotated[str, Field(pattern=r"^[a-zA-Z0-9._-]{3,50}$")]
RegistrationNumber = Annotated[str, Field(min_length=3, max_length=50)]
Mobile = Annotated[str, AfterValidator(normalize_mobile)]
Password = Annotated[str, AfterValidator(_check_password)]
UTCDateTime = Annotated[datetime, AfterValidator(_assume_utc)]

Gender = Literal["M", "F", "O", "U"]
RoleCode = Literal["hospital_admin", "doctor", "receptionist", "health_info_staff"]
ClinicalStatus = Literal["active", "recurrence", "inactive", "resolved"]


# ===========================================================================
# 3. Common models
# ===========================================================================

class ORMModel(BaseModel):
    """Base for response models that are filled from database rows (e.g. a Patient object)."""
    model_config = ConfigDict(from_attributes=True)


T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    """One page of a list. Page[PatientSummary] means: a page whose items are PatientSummary."""
    items: list[T]
    total: int
    page: int
    page_size: int


# ===========================================================================
# 4. Sign-in and staff accounts
# ===========================================================================

class LoginRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: Password


class StaffBrief(ORMModel):
    id: int
    username: str
    full_name: str
    is_active: bool


class UserOut(StaffBrief):
    email: str | None
    phone: str | None
    role_code: str
    role_name: str
    hospital_id: int | None
    last_login_at: UTCDateTime | None
    created_at: UTCDateTime


# The signed-in user, with what they are allowed to do.
class CurrentUser(UserOut):
    hospital_name: str | None
    permissions: list[str]
    doctor_id: int | None = None
    session_idle_minutes: int


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: CurrentUser


class StaffCreate(BaseModel):
    username: Username
    password: Password
    full_name: Name
    email: OptEmail = None
    phone: OptPhone = None
    role: RoleCode


class StaffUpdate(BaseModel):
    full_name: Name | None = None
    email: OptEmail = None
    phone: OptPhone = None
    role: RoleCode | None = None
    is_active: bool | None = None
    password: Password | None = None


class RoleOut(ORMModel):
    code: str
    name: str
    description: str | None
    permissions: list[str] = []


# ===========================================================================
# 5. Hospitals (and the network administrator's view of them)
# ===========================================================================

class HospitalUpdate(BaseModel):
    name: Name | None = None
    hfr_id: OptStr = None
    abdm_hip_id: OptStr = None
    abdm_hiu_id: OptStr = None
    facility_type: OptStr = None
    address: OptStr = None
    city: OptStr = None
    state: OptStr = None
    pincode: OptPincode = None
    phone: OptPhone = None
    email: OptEmail = None


class HospitalOut(ORMModel):
    id: int
    name: str
    code: str
    hfr_id: str | None
    abdm_hip_id: str | None
    abdm_hiu_id: str | None
    facility_type: str | None
    address: str | None
    city: str | None
    state: str | None
    pincode: str | None
    phone: str | None
    email: str | None
    created_at: UTCDateTime


class NetworkHospitalUpdate(HospitalUpdate):
    is_active: bool | None = None


# The administrator account created together with a new hospital.
class FirstAdmin(BaseModel):
    username: Username
    full_name: Name
    password: Password


class NetworkHospitalCreate(HospitalUpdate):
    name: Name
    code: Annotated[str, Field(pattern=r"^[A-Za-z0-9]{2,10}$")]
    admin: FirstAdmin | None = None


class HospitalStats(BaseModel):
    staff: int
    active_staff: int
    doctors: int
    patients: int
    shared_records: int


class NetworkHospitalOut(HospitalOut):
    is_active: bool
    stats: HospitalStats
    admins: list[StaffBrief]


# ===========================================================================
# 6. Doctors
# ===========================================================================

class DoctorCreate(BaseModel):
    full_name: Name
    registration_number: Annotated[RegistrationNumber, Blank]
    hpr_id: OptStr = None
    specialization: OptStr = None
    qualification: OptStr = None
    department: OptStr = None
    phone: OptPhone = None
    email: OptEmail = None
    user_id: int | None = None


class DoctorUpdate(DoctorCreate):
    # Same fields as DoctorCreate, but every one is optional
    full_name: Name | None = None
    registration_number: Annotated[RegistrationNumber | None, Blank] = None
    is_active: bool | None = None


class DoctorOut(DoctorCreate, ORMModel):
    id: int
    is_active: bool
    username: str | None = None
    created_at: UTCDateTime


# ===========================================================================
# 7. Patients
# ===========================================================================

class PatientFields(BaseModel):
    """Fields shared by patient registration (PatientCreate) and patient update (PatientUpdate)."""
    full_name: Name
    gender: Gender
    mobile: Mobile
    date_of_birth: date | None = None
    age: Annotated[int | None, Field(ge=0, le=130)] = None
    address_line: OptStr = None
    city: OptStr = None
    state: OptStr = None
    pincode: OptPincode = None
    abha_number: OptAbhaNumber = None
    abha_address: OptAbhaAddress = None
    emergency_contact_name: OptStr = None
    emergency_contact_phone: OptMobile = None
    emergency_contact_relation: OptStr = None

    @model_validator(mode="after")
    def check_dob(self):
        if self.date_of_birth and self.date_of_birth > date.today():
            raise ValueError("Date of birth cannot be in the future")
        return self

    @property
    def year_of_birth(self) -> int | None:
        """From the date of birth, or else from the age."""
        if self.date_of_birth:
            return self.date_of_birth.year
        if self.age is None:
            return None
        return date.today().year - self.age


class PatientCreate(PatientFields):
    confirm_not_duplicate: bool = False
    # Set when the details came from ABDM with the patient's approval: the ABHA is then marked verified
    abha_profile_request_id: int | None = None

    @model_validator(mode="after")
    def need_dob_or_age(self):
        if self.date_of_birth is None and self.age is None:
            raise ValueError("Provide either date of birth or age")
        return self


class PatientUpdate(PatientFields):
    full_name: Name | None = None
    gender: Gender | None = None
    mobile: Mobile | None = None


class AbhaVerifyRequest(BaseModel):
    method: Literal["physical_abha_card", "abha_app_profile"]
    note: Annotated[str, Field(min_length=5, max_length=300)]


class PatientSummary(ORMModel):
    id: int
    patient_code: str
    full_name: str
    gender: str
    date_of_birth: date | None
    year_of_birth: int
    mobile: str
    abha_number: str | None
    abha_address: str | None
    abha_verified: bool
    created_at: UTCDateTime


class PatientOut(PatientSummary):
    address_line: str | None
    city: str | None
    state: str | None
    pincode: str | None
    abha_verified_at: UTCDateTime | None
    abha_verification_method: str | None
    abha_verified_by_name: str | None = None
    emergency_contact_name: str | None
    emergency_contact_phone: str | None
    emergency_contact_relation: str | None
    registered_by_name: str | None = None
    updated_at: UTCDateTime


class DuplicateCandidate(BaseModel):
    patient: PatientSummary
    level: Literal["exact", "likely", "possible"]
    reasons: list[str]


# ===========================================================================
# 8. Audit log and dashboard
# ===========================================================================

class AuditLogOut(ORMModel):
    id: int
    action: str
    entity_type: str | None
    entity_id: str | None
    details: dict | None
    ip_address: str | None
    user_id: int | None
    user_name: str | None = None
    created_at: UTCDateTime


class DashboardStats(BaseModel):
    total_patients: int
    patients_today: int
    abha_verified_patients: int
    active_doctors: int
    active_staff: int
    consultations_today: int


class DashboardOut(BaseModel):
    stats: DashboardStats
    recent_patients: list[PatientSummary]
    recent_activity: list[AuditLogOut]


# ===========================================================================
# 9. Clinical code lists
# ===========================================================================

# key: (label, LOINC code, unit, lowest allowed value, highest allowed value)
VITAL_SIGNS = {
    "temperature": ("Body temperature", "8310-5", "Cel", 30, 45),
    "pulse": ("Heart rate", "8867-4", "/min", 20, 250),
    "respiratory_rate": ("Respiratory rate", "9279-1", "/min", 4, 80),
    "systolic_bp": ("Systolic blood pressure", "8480-6", "mm[Hg]", 50, 260),
    "diastolic_bp": ("Diastolic blood pressure", "8462-4", "mm[Hg]", 30, 160),
    "spo2": ("Oxygen saturation", "2708-6", "%", 50, 100),
    "weight": ("Body weight", "29463-7", "kg", 0.3, 400),
    "height": ("Body height", "8302-2", "cm", 20, 250),
}

# key: (label, SNOMED CT code, SNOMED CT name)
ROUTES = {
    "oral": ("Oral", "26643006", "Oral route"),
    "iv": ("Intravenous", "47625008", "Intravenous route"),
    "im": ("Intramuscular", "78421000", "Intramuscular route"),
    "sc": ("Subcutaneous", "34206005", "Subcutaneous route"),
    "topical": ("Topical", "6064005", "Topical route"),
    "sublingual": ("Sublingual", "37839007", "Sublingual route"),
    "inhalation": ("Inhalation", "447694001", "Respiratory tract route"),
    "nasal": ("Nasal", "46713006", "Nasal route"),
    "ophthalmic": ("Eye", "54485002", "Ophthalmic route"),
    "otic": ("Ear", "10547007", "Otic route"),
    "rectal": ("Rectal", "37161004", "Rectal route"),
}

# key: (label, FHIR timing; None = no fixed timing)
FREQUENCIES = {
    "OD": ("Once daily", {"frequency": 1, "period": 1, "periodUnit": "d"}),
    "BD": ("Twice daily", {"frequency": 2, "period": 1, "periodUnit": "d"}),
    "TDS": ("Three times daily", {"frequency": 3, "period": 1, "periodUnit": "d"}),
    "QID": ("Four times daily", {"frequency": 4, "period": 1, "periodUnit": "d"}),
    "Q6H": ("Every 6 hours", {"frequency": 1, "period": 6, "periodUnit": "h"}),
    "Q8H": ("Every 8 hours", {"frequency": 1, "period": 8, "periodUnit": "h"}),
    "HS": ("At bedtime", {"frequency": 1, "period": 1, "periodUnit": "d", "when": ["HS"]}),
    "WEEKLY": ("Once a week", {"frequency": 1, "period": 1, "periodUnit": "wk"}),
    "SOS": ("When required", None),
    "STAT": ("Immediately, once", {"count": 1}),
}

# The Vitals model gets one optional number field per vital sign above, with its allowed range.
# (create_model builds a Pydantic class from a dict, so the list above stays the only place to edit.)
vital_fields = {}
for key, (label, _loinc, unit, low, high) in VITAL_SIGNS.items():
    vital_fields[key] = (float | None, Field(None, ge=low, le=high, description=f"{label} ({unit})"))
Vitals = create_model("Vitals", **vital_fields)


# ===========================================================================
# 10. Consultations, diagnoses and prescriptions
# ===========================================================================

# Used when rejecting or cancelling something.
class ReasonRequest(BaseModel):
    reason: Annotated[str, Field(min_length=3, max_length=300)]


class DoctorBrief(ORMModel):
    id: int
    full_name: str
    registration_number: str
    specialization: str | None
    qualification: str | None


class RecordMeta(ORMModel):
    """Status fields shared by consultations, prescriptions and documents."""
    status: str
    status_reason: str | None
    created_by_name: str
    approved_by_name: str | None
    approved_at: UTCDateTime | None
    created_at: UTCDateTime
    updated_at: UTCDateTime


IcdCode = Annotated[str, Field(pattern=r"^[A-Z][0-9]{2}(\.[0-9A-Z]{1,4})?$")]  # e.g. J02.9


class ConditionIn(BaseModel):
    display: Annotated[str, Blank, Field(min_length=1, max_length=300)]
    code: Annotated[IcdCode | None, BeforeValidator(_clean_icd10_code)] = None
    clinical_status: ClinicalStatus = "active"
    verification_status: Literal["provisional", "confirmed", "differential"] = "provisional"
    onset_date: date | None = None
    note: OptStr = None


class ConditionOut(ConditionIn, ORMModel):
    id: int
    encounter_id: int


class ConditionStatusUpdate(BaseModel):
    clinical_status: ClinicalStatus


class EncounterCreate(BaseModel):
    patient_id: int
    visit_at: datetime | None = None


class EncounterUpdate(BaseModel):
    visit_at: datetime | None = None
    chief_complaint: OptText = None
    history_present_illness: OptText = None
    clinical_findings: OptText = None
    vitals: Vitals | None = None
    treatment_plan: OptText = None
    follow_up_instructions: OptText = None
    follow_up_date: date | None = None
    doctor_notes: OptText = None
    diagnoses: list[ConditionIn] | None = None


class EncounterOut(RecordMeta):
    id: int
    patient: PatientSummary
    doctor: DoctorBrief
    visit_at: UTCDateTime
    chief_complaint: str | None
    history_present_illness: str | None
    clinical_findings: str | None
    vitals: dict | None
    treatment_plan: str | None
    follow_up_instructions: str | None
    follow_up_date: date | None
    doctor_notes: str | None
    conditions: list[ConditionOut]


class PrescriptionItemIn(BaseModel):
    medicine_name: Name
    dosage: Annotated[str, Blank, Field(min_length=1, max_length=100)]
    route: Literal[tuple(ROUTES)]            # one of the keys of ROUTES, e.g. "oral"
    frequency: Literal[tuple(FREQUENCIES)]   # one of the keys of FREQUENCIES, e.g. "BD"
    duration_days: Annotated[int, Field(ge=1, le=365)]
    quantity: Annotated[int | None, Field(ge=1, le=10000)] = None
    instructions: OptStr = None


class PrescriptionIn(BaseModel):
    items: Annotated[list[PrescriptionItemIn], Field(min_length=1)]
    notes: OptText = None


class PrescriptionCreate(PrescriptionIn):
    encounter_id: int


class PrescriptionItemOut(PrescriptionItemIn, ORMModel):
    id: int


class PrescriptionOut(RecordMeta):
    id: int
    encounter_id: int
    patient: PatientSummary
    doctor: DoctorBrief
    prescription_date: date
    notes: str | None
    items: list[PrescriptionItemOut]


class PatientHistory(BaseModel):
    patient: PatientOut
    active_conditions: list[ConditionOut]
    consultations: list[EncounterOut]
    prescriptions: list[PrescriptionOut]


# ===========================================================================
# 11. Uploaded documents and FHIR records
# ===========================================================================

class DocumentUpdate(BaseModel):
    document_type: Literal["prescription", "lab_report", "opd_consultation", "discharge_summary",
                           "immunization", "wellness", "clinical_note", "other"] | None = None
    patient_id: int | None = None
    author_doctor_id: int | None = None
    data: dict | None = None


class DocumentSummary(RecordMeta):
    id: int
    patient: PatientSummary | None
    document_type: str
    file_name: str
    content_type: str
    file_size: int
    extraction_status: str
    extraction_error: str | None


class DocumentOut(DocumentSummary):
    author_doctor: DoctorBrief | None
    ai_model: str | None
    text: str | None
    data: dict | None
    requirements: list[str] = []
    review_counts: dict[str, int] = {}
    warnings: list[str] = []
    fhir_record_id: int | None = None


class FhirGenerate(BaseModel):
    source_type: Literal["consultation", "prescription", "document"]
    source_id: int


class FhirRecordSummary(ORMModel):
    id: int
    patient: PatientSummary
    source_type: str
    source_id: int
    record_type: str
    title: str
    version: int
    validation_status: str
    validated_at: UTCDateTime | None
    generated_at: UTCDateTime
    hip_eligible: bool


class FhirRecordOut(FhirRecordSummary):
    bundle: dict
    prechecks: list[dict]
    validation_issues: list[dict] | None
    validator: str | None
