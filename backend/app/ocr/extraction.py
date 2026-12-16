"""The shape of an extracted clinical record, and reading the text out of an uploaded document."""
import xml.etree.ElementTree as ET
import zipfile
from io import BytesIO
from typing import Generic, Iterator, Literal, TypeVar

from pydantic import BaseModel

from app.ocr import engine

DocumentType = Literal["prescription", "lab_report", "opd_consultation", "discharge_summary",
                       "immunization", "wellness", "clinical_note", "other"]
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
UNCERTAIN_BELOW = 0.8  # values the parser is less sure of than this are shown to staff for checking

F = TypeVar("F")


class AIField(BaseModel):
    value: str | None  # the value as written, or None if the document does not say
    confidence: float  # 0 to 1: how sure the parser is
    evidence: str | None  # the line of the document the value came from


class ReviewField(BaseModel):
    value: str | None = None
    confidence: float | None = None
    evidence: str | None = None
    source: Literal["ai", "manual"] = "manual"
    status: Literal["extracted", "uncertain", "missing"] = "missing"
    review: Literal["pending", "accepted", "rejected", "edited"] = "pending"


class PatientDetails(BaseModel, Generic[F]):
    name: F
    age: F
    gender: F
    date_of_birth: F
    mobile: F
    abha_number: F
    hospital_patient_id: F


class DoctorDetails(BaseModel, Generic[F]):
    name: F
    registration_number: F
    qualification: F
    specialization: F
    facility_name: F


class EncounterDetails(BaseModel, Generic[F]):
    visit_date: F
    admission_date: F
    discharge_date: F
    chief_complaint: F
    history_of_present_illness: F
    examination_findings: F
    hospital_course: F
    treatment_plan: F
    follow_up: F
    instructions: F


class Diagnosis(BaseModel, Generic[F]):
    text: F
    icd10_code: F  # only if the document prints one


class Allergy(BaseModel, Generic[F]):
    substance: F
    reaction: F


class Vital(BaseModel, Generic[F]):
    name: F
    value: F
    unit: F


class Medication(BaseModel, Generic[F]):
    name: F
    dosage: F
    route: F
    frequency: F
    duration: F
    quantity: F
    instructions: F


class LabResult(BaseModel, Generic[F]):
    test_name: F
    value: F
    unit: F
    reference_range: F
    flag: F  # abnormal flag as printed: H, L or *
    panel_name: F


class Immunization(BaseModel, Generic[F]):
    vaccine: F
    date: F
    dose_number: F
    lot_number: F


class Extraction(BaseModel, Generic[F]):
    document_type: DocumentType
    document_date: F
    patient: PatientDetails[F]
    doctor: DoctorDetails[F]
    encounter: EncounterDetails[F]
    diagnoses: list[Diagnosis[F]]
    allergies: list[Allergy[F]]
    vitals: list[Vital[F]]
    medications: list[Medication[F]]
    lab_results: list[LabResult[F]]
    immunizations: list[Immunization[F]]
    report_conclusion: F
    notes: F


class ReviewedRecord(Extraction[ReviewField]):
    lab_results: list[LabResult[ReviewField]] = []


def iter_fields(model: BaseModel, path: str = "") -> Iterator[tuple[str, ReviewField]]:
    """Every field of a record with its path, e.g. ("medications[0].dosage", field)."""
    for name in type(model).model_fields:
        value = getattr(model, name)

        # Make a list of (path, item): lists get [0], [1], ... in their path
        if isinstance(value, list):
            items = [(f"{path}{name}[{i}]", item) for i, item in enumerate(value)]
        else:
            items = [(f"{path}{name}", value)]

        for item_path, item in items:
            if isinstance(item, ReviewField):
                yield item_path, item
            elif isinstance(item, BaseModel):
                # A group of fields (e.g. patient, or one medicine): go inside it
                yield from iter_fields(item, item_path + ".")


def refresh_status(record: ReviewedRecord) -> ReviewedRecord:
    """Mark each field missing, uncertain or extracted; confident parser values are accepted automatically."""
    for _, f in iter_fields(record):
        if f.value is None or f.review == "rejected":
            f.status = "missing"
        elif f.source == "ai" and ((f.confidence or 0) < UNCERTAIN_BELOW or not f.evidence):
            f.status = "uncertain"
        else:
            f.status = "extracted"
            # Confident (>= 80 %) AI values with evidence are accepted automatically; staff only check the rest
            if f.source == "ai" and f.review == "pending":
                f.review = "accepted"
    return record


def to_reviewed(extraction: Extraction[AIField]) -> ReviewedRecord:
    """Extracted values -> a record for staff to review."""
    record = ReviewedRecord.model_validate(extraction.model_dump())
    for _, f in iter_fields(record):
        f.source = "ai"
    return refresh_status(record)


def blank_record(document_type: str = "other") -> ReviewedRecord:
    """An empty record for staff to fill in by hand (used when extraction fails)."""
    def blank(model):
        # {"name": {}, "age": {}, ...}: each {} becomes an empty ReviewField
        return {name: {} for name in model.model_fields}
    return ReviewedRecord.model_validate({
        "document_type": document_type, "document_date": {}, "report_conclusion": {}, "notes": {},
        "patient": blank(PatientDetails), "doctor": blank(DoctorDetails), "encounter": blank(EncounterDetails),
        "diagnoses": [], "allergies": [], "vitals": [], "medications": [], "lab_results": [], "immunizations": []})


def value(f: ReviewField | None) -> str | None:
    """The value of a field; None when it is empty or staff rejected it."""
    if f is None or f.review == "rejected":
        return None
    return f.value


class ExtractionError(Exception):
    """Reading the document failed (the message is shown to staff)."""
    pass


def document_text(data: bytes, content_type: str) -> str | None:
    """Text of a DOCX or TXT file (None for PDFs and images, which need OCR)."""
    if content_type == DOCX_TYPE:
        # A DOCX file is a zip; the text is in word/document.xml as paragraphs (<w:p>) of text pieces (<w:t>)
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        with zipfile.ZipFile(BytesIO(data)) as z:
            root = ET.fromstring(z.read("word/document.xml"))
        lines = []
        for paragraph in root.iter(f"{ns}p"):
            pieces = [piece.text or "" for piece in paragraph.iter(f"{ns}t")]
            lines.append("".join(pieces))
        return "\n".join(lines).strip()
    if content_type == "text/plain":
        return data.decode("utf-8", errors="replace")
    return None


def read_text(data: bytes, content_type: str) -> str:
    """Plain text of the document: OCR for PDFs and images, direct reading for DOCX and TXT."""
    if content_type == "application/pdf" or content_type in IMAGE_TYPES:
        try:
            text = engine.ocr(data, content_type)
        except engine.OCRError as exc:
            raise ExtractionError(str(exc)) from exc
    else:
        text = document_text(data, content_type)
    if not text:
        raise ExtractionError("The document contains no readable text")
    return text
