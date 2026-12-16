"""
FHIR records: turn an approved consultation, prescription or document into a FHIR bundle and validate it.

    GET  /api/fhir/records                    -> list
    POST /api/fhir/records                    -> make (or remake) the FHIR record of an approved source
    GET  /api/fhir/records/{id}               -> one record with its bundle
    POST /api/fhir/records/{id}/validate      -> check it with the official HL7 validator
    GET  /api/fhir/records/{id}/download      -> the bundle as a .json file

How a record is made:
  1. consultation_source / prescription_source / document_source collect the data (a ClinicalContent)
  2. fhir.build_bundle() turns it into a FHIR document bundle
  3. prechecks() does quick local checks; validate() runs the HL7 validator (Java)
"""
import base64
import json
import re
import subprocess
import tempfile
import urllib.parse
import urllib.request
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import fhir
from app.config import settings
from app.database import get_db
from app.fhir import ICD10, VITAL_SIGNS, ClinicalContent
from app.models import ClinicalDocument, Encounter, FhirRecord, Prescription, User, utcnow
from app.ocr.extraction import ReviewedRecord, value
from app.schemas import FhirGenerate, FhirRecordOut, FhirRecordSummary, Page
from app.security import require
from app.services import Paging, audit, get_or_404, paginate

router = APIRouter(prefix="/fhir", tags=["fhir"])

# Document type -> FHIR record type (other types become "HealthDocumentRecord")
DOCUMENT_TYPES = {
    "prescription": "PrescriptionRecord",
    "lab_report": "DiagnosticReportRecord",
    "opd_consultation": "OPConsultRecord",
    "discharge_summary": "DischargeSummaryRecord",
    "immunization": "ImmunizationRecord",
    "wellness": "WellnessRecord",
}

# Lab result flags as printed on reports -> FHIR interpretation codes (H = high, L = low, A = abnormal, N = normal)
FLAGS = {"H": "H", "HIGH": "H", "↑": "H", "L": "L", "LOW": "L", "↓": "L",
         "*": "A", "A": "A", "ABNORMAL": "A", "N": "N", "NORMAL": "N"}

# Words used on prescriptions -> our route keys
ROUTE_WORDS = {"po": "oral", "by mouth": "oral", "intravenous": "iv", "intramuscular": "im", "s/c": "sc",
               "subcutaneous": "sc", "local application": "topical", "sl": "sublingual", "inhaled": "inhalation",
               "eye": "ophthalmic", "ear": "otic", "pr": "rectal"}

# Words used on prescriptions -> our frequency keys ("bd", "twice daily", "1-0-1" -> "BD", ...)
FREQUENCY_WORDS = {}
for _key, (_label, _timing) in fhir.FREQUENCIES.items():
    FREQUENCY_WORDS[_key.lower()] = _key        # "bd" -> "BD"
for _key, (_label, _timing) in fhir.FREQUENCIES.items():
    FREQUENCY_WORDS[_label.lower()] = _key      # "twice daily" -> "BD"
FREQUENCY_WORDS.update({
    "once a day": "OD", "1-0-0": "OD", "0-0-1": "HS", "bid": "BD", "twice a day": "BD", "1-0-1": "BD",
    "tid": "TDS", "thrice daily": "TDS", "three times a day": "TDS", "1-1-1": "TDS", "four times a day": "QID",
    "1-1-1-1": "QID", "weekly": "WEEKLY", "prn": "SOS", "as needed": "SOS",
})


# ---------------------------------------------------------------------------
# 1. Collecting the data of a record
# ---------------------------------------------------------------------------

@lru_cache(maxsize=2000)   # remember answers, so each code is looked up only once
def terminology_display(system: str, code: str) -> str | None:
    """Ask the terminology server for the official name of a code (e.g. an ICD-10 code). None if unknown."""
    query = urllib.parse.urlencode({"system": system, "code": code})
    url = f"{settings.fhir_tx_server}/r4/CodeSystem/$lookup?{query}"
    try:
        # A bad server address (ValueError) or no connection (OSError) just means "unknown"
        http_request = urllib.request.Request(url, headers={"Accept": "application/fhir+json"})
        with urllib.request.urlopen(http_request, timeout=20) as response:
            parameters = json.load(response).get("parameter", [])
    except (OSError, ValueError):
        return None

    for parameter in parameters:
        if parameter.get("name") == "display":
            return parameter.get("valueString")
    return None


def condition(text: str, code: str | None, warnings: list[str], **fields) -> dict:
    """A diagnosis for the bundle. The ICD-10 code is used only if the terminology server knows it."""
    display = terminology_display(ICD10, code) if code else None
    if code and display is None:
        warnings.append(f"{text}: ICD-10 code {code} could not be verified on the terminology server, "
                        "so the diagnosis is exported as text only")
    icd10 = (code, display) if display else None
    return {"text": text, "icd10": icd10, **fields}


def medication(i) -> dict:
    """A prescription item for the bundle."""
    return {"name": i.medicine_name, "dosage": i.dosage, "route": i.route, "frequency": i.frequency,
            "duration_days": i.duration_days, "quantity": i.quantity, "instructions": i.instructions}


def consultation_source(e: Encounter, prescriptions: list[Prescription]):
    """Data of an approved consultation. Returns (content, patient, author doctor, other doctors, warnings)."""
    warnings = []

    follow_up_parts = []
    if e.follow_up_instructions:
        follow_up_parts.append(e.follow_up_instructions)
    if e.follow_up_date:
        follow_up_parts.append(f"Review on {e.follow_up_date.isoformat()}.")
    follow_up = " ".join(follow_up_parts)

    conditions = []
    for c in e.conditions:
        conditions.append(condition(c.display, c.code, warnings, clinical_status=c.clinical_status,
                                    onset=c.onset_date, verification=c.verification_status, note=c.note))

    observations = []
    for key, number_value in (e.vitals or {}).items():
        if number_value is not None and key in VITAL_SIGNS:
            observations.append({"name": VITAL_SIGNS[key][0], "key": key, "value": number_value})

    # Medicines from this doctor's approved prescriptions of the visit
    medications = []
    for prescription in prescriptions:
        if prescription.doctor_id == e.doctor_id:
            for item in prescription.items:
                medications.append(medication(item))

    content = ClinicalContent(
        record_type="OPConsultRecord", key=f"consultation-{e.id}", title="Consultation record", date=e.approved_at,
        encounter={"start": e.visit_at, "reason": e.chief_complaint},
        conditions=conditions,
        observations=observations,
        medications=medications,
        text={"chief_complaint": e.chief_complaint, "history": e.history_present_illness,
              "findings": e.clinical_findings, "plan": e.treatment_plan, "follow_up": follow_up},
    )
    return content, e.patient, e.doctor, [], warnings


def prescription_source(p: Prescription):
    """Data of an approved prescription."""
    encounter_status = "finished" if p.encounter.status == "approved" else "in-progress"
    content = ClinicalContent(
        record_type="PrescriptionRecord", key=f"prescription-{p.id}", title="Prescription", date=p.approved_at,
        encounter={"start": p.encounter.visit_at, "status": encounter_status},
        medications=[medication(item) for item in p.items],
        text={"notes": p.notes},
    )
    return content, p.patient, p.doctor, [], []


def number(text: str | None) -> float | None:
    """'1,250.5' -> 1250.5; not a number -> None"""
    if not text:
        return None
    try:
        return float(text.replace(",", "").strip())
    except ValueError:
        return None


def _day(label: str, raw: str | None, warnings: list[str]) -> datetime | None:
    """'2026-01-05' -> datetime (midnight). Anything else adds a warning and gives None."""
    if not raw:
        return None
    try:
        return datetime.combine(date.fromisoformat(raw.strip()), datetime.min.time())
    except ValueError:
        warnings.append(f"{label} '{raw}' is not in YYYY-MM-DD format, so it was not used")
        return None


def _partial_date(text: str | None) -> str | None:
    """Keeps '2024', '2024-05' or '2024-05-17'; anything else becomes None."""
    if text and re.fullmatch(r"\s*\d{4}(-\d{2}(-\d{2})?)?\s*", text):
        return text.strip()
    return None


def _document_medications(record: ReviewedRecord) -> list[dict]:
    medications = []
    for m in record.medications:
        if not value(m.name):
            continue

        # Route: "PO" -> "oral"; unknown routes are left out
        route = " ".join((value(m.route) or "").lower().split())
        route = ROUTE_WORDS.get(route, route)
        if route not in fhir.ROUTES:
            route = None

        # Duration: "x 5 days" -> 5, "2 weeks" -> 14; otherwise keep the text
        duration = value(m.duration)
        match = re.fullmatch(r"\s*(?:x\s*)?(\d+)\s*(d|days?|w|wks?|weeks?)\s*", duration or "", re.I)
        days = None
        if match:
            days = int(match[1])
            if match[2].lower().startswith("w"):
                days = days * 7

        quantity = number(value(m.quantity))
        frequency_text = " ".join((value(m.frequency) or "").lower().split())

        medications.append({
            "name": value(m.name),
            "dosage": value(m.dosage),
            "route": route,
            "frequency": FREQUENCY_WORDS.get(frequency_text),
            "frequency_text": value(m.frequency),
            "duration_days": days,
            "duration_text": None if days else duration,
            "quantity": int(quantity) if quantity and quantity.is_integer() else None,
            "instructions": value(m.instructions),
        })
    return medications


def _document_lab_reports(doc: ClinicalDocument, record: ReviewedRecord, visit) -> list[dict]:
    results = []
    for r in record.lab_results:
        if not value(r.test_name) or value(r.value) is None:
            continue
        # "13.0 - 17.0 g/dL" -> low 13.0, high 17.0; other ranges are kept as text
        limits = re.fullmatch(r"\s*([\d.]+)\s*(?:-|–|to)\s*([\d.]+)\s*\S*\s*", value(r.reference_range) or "")
        results.append({
            "name": value(r.test_name),
            "value": value(r.value),
            "value_num": number(value(r.value)),
            "unit": value(r.unit),
            "ref_low": float(limits[1]) if limits else None,
            "ref_high": float(limits[2]) if limits else None,
            "ref_text": None if limits else value(r.reference_range),
            "interpretation": FLAGS.get((value(r.flag) or "").strip().upper()),
        })
    if not results:
        return []

    # One report; named after the panel when all results come from the same panel
    panels = {value(r.panel_name) for r in record.lab_results if value(r.panel_name)}
    name = panels.pop() if len(panels) == 1 else "Laboratory report"
    return [{"name": name, "results": results, "conclusion": value(record.report_conclusion),
             "issued": doc.approved_at, "effective": visit, "interpreter": doc.approved_by_doctor_id}]


def document_source(doc: ClinicalDocument):
    """Data of an approved (OCR-read and staff-checked) document."""
    record = ReviewedRecord.model_validate(doc.data)
    warnings = []
    kind = DOCUMENT_TYPES.get(doc.document_type, "HealthDocumentRecord")
    enc = record.encounter

    # Dates
    visit = _day("Visit/document date", value(enc.visit_date) or value(record.document_date), warnings)
    admitted = _day("Admission date", value(enc.admission_date), warnings)
    discharged = _day("Discharge date", value(enc.discharge_date), warnings)

    encounter = None
    if kind == "DischargeSummaryRecord" and admitted:
        encounter = {"start": admitted, "end": discharged, "inpatient": True}
    elif kind == "OPConsultRecord" and visit:
        encounter = {"start": visit, "reason": value(enc.chief_complaint)}

    # Vaccinations
    immunizations = []
    for im in record.immunizations:
        if not value(im.vaccine):
            continue
        dose = number(value(im.dose_number))
        immunizations.append({"vaccine": value(im.vaccine), "occurrence": _partial_date(value(im.date)),
                              "lot_number": value(im.lot_number),
                              "dose_number": int(dose) if dose and dose.is_integer() else None})

    # Diagnoses, allergies, measurements
    conditions = []
    for d in record.diagnoses:
        if value(d.text):
            code = (value(d.icd10_code) or "").strip().upper() or None
            conditions.append(condition(value(d.text), code, warnings))

    allergies = []
    for a in record.allergies:
        if value(a.substance):
            allergies.append({"text": value(a.substance), "reaction": value(a.reaction)})

    observations = []
    for x in record.vitals:
        if value(x.name) and value(x.value):
            observations.append({"name": value(x.name), "value": number(value(x.value)), "value_text": value(x.value),
                                 "unit": value(x.unit)})

    # Free text and the original file (attached to the bundle)
    notes = "\n".join(filter(None, [value(enc.instructions), value(record.notes)])) or None
    file_bytes = (settings.upload_dir / doc.storage_name).read_bytes()

    content = ClinicalContent(
        record_type=kind, key=f"document-{doc.id}", title=doc.file_name, date=doc.approved_at, encounter=encounter,
        conditions=conditions,
        allergies=allergies,
        observations=observations,
        medications=_document_medications(record),
        reports=_document_lab_reports(doc, record, visit),
        immunizations=immunizations,
        text={"chief_complaint": value(enc.chief_complaint), "history": value(enc.history_of_present_illness),
              "findings": value(enc.examination_findings), "plan": value(enc.treatment_plan),
              "follow_up": value(enc.follow_up), "hospital_course": value(enc.hospital_course), "notes": notes},
        attachment={"content_type": doc.content_type, "data": base64.b64encode(file_bytes).decode(),
                    "title": doc.file_name},
    )
    doctors = [doc.approved_by_doctor] if doc.approved_by_doctor else []
    return content, doc.patient, doc.author_doctor, doctors, warnings


# ---------------------------------------------------------------------------
# 2. Checking a bundle
# ---------------------------------------------------------------------------

# What some resources must contain (ABDM profiles): resource type -> [(element, description)]
REQUIRED = {
    "DiagnosticReport": [("result", "at least one result"), ("conclusion", "a conclusion"),
                         ("resultsInterpreter", "an approving doctor (results interpreter)")],
    "MedicationRequest": [("dosageInstruction", "dosage instructions"), ("requester", "a prescriber")],
    "Immunization": [("occurrenceDateTime", "a vaccination date as YYYY, YYYY-MM or YYYY-MM-DD")],
    "Composition": [("section", "at least one section with content"), ("author", "an author")],
}


def issue(severity: str, category: str, message: str, location: str | None = None) -> dict:
    return {"severity": severity, "category": category, "message": message, "location": location}


def describe(entry: dict) -> str:
    """A short name for a bundle entry, e.g. 'MedicationRequest (Paracetamol 500 mg)'."""
    resource = entry.get("resource", {})
    concept = resource.get("code") or resource.get("medicationCodeableConcept") or resource.get("vaccineCode") or {}
    label = concept.get("text") or resource.get("title")
    resource_type = resource.get("resourceType", "?")
    if isinstance(label, str):
        return f"{resource_type} ({label})"
    return resource_type


def prechecks(bundle: dict, warnings: list[str] = ()) -> list[dict]:
    """Quick local checks before the (slow) HL7 validator."""
    issues = [issue("warning", "data", warning) for warning in warnings]
    entries = bundle.get("entry", [])

    # The bundle must be a document that starts with its Composition
    starts_with_composition = entries and entries[0]["resource"].get("resourceType") == "Composition"
    if bundle.get("type") != "document" or not starts_with_composition:
        issues.append(issue("error", "structure", "A document Bundle must be of type 'document' and start with its Composition"))
        return issues

    known_urls = {entry.get("fullUrl") for entry in entries}
    for i, entry in enumerate(entries):
        resource = entry["resource"]

        # Every reference must point to an entry of the bundle
        references = re.findall(r'"reference": "(urn:uuid:[^"]+)"', json.dumps(resource))
        for target in references:
            if target not in known_urls:
                issues.append(issue("error", "reference", f"{describe(entry)} refers to {target}, which is not in the bundle",
                                    f"entry[{i}]"))

        # Required elements
        for element, what in REQUIRED.get(resource["resourceType"], []):
            if not resource.get(element):
                issues.append(issue("error", "required", f"{describe(entry)} needs {what}", f"entry[{i}]"))
    return issues


def validator_available() -> bool:
    return settings.fhir_validator_jar.exists()


def _find_java() -> str:
    """JAVA_PATH from .env, else the Java bundled in backend/tools, else "java" from the PATH."""
    if settings.java_path:
        return settings.java_path
    tools = settings.fhir_validator_jar.parent
    candidates = list(tools.glob("jdk-*/bin/java.exe")) + list(tools.glob("jdk-*/bin/java"))
    if candidates:
        return str(candidates[0])
    return "java"


def validate(bundle: dict) -> tuple[str, list[dict], str]:
    """Run the HL7 FHIR validator. Returns (status "valid"/"invalid"/"error", issues, validator description)."""
    if not validator_available():
        return "error", [issue("error", "validator", "HL7 FHIR validator is not installed (run scripts\\setup_validator.ps1)")], ""

    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "bundle.json"
        output = Path(tmp) / "outcome.json"
        source.write_text(json.dumps(bundle), encoding="utf-8")

        command = [_find_java(), "-jar", str(settings.fhir_validator_jar), str(source),
                   "-version", fhir.FHIR_VERSION, "-ig", fhir.IG_PACKAGE, "-tx", settings.fhir_tx_server,
                   "-output", str(output)]
        try:
            run = subprocess.run(command, capture_output=True, text=True, timeout=900)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return "error", [issue("error", "validator", f"The validator could not run: {exc}")], ""

        if not output.exists():
            return "error", [issue("error", "validator", "The validator produced no result: " + run.stdout[-500:])], ""
        outcome = json.loads(output.read_text(encoding="utf-8"))

    version = "HL7 FHIR Validator"
    for line in run.stdout.splitlines():
        if "FHIR Validation tool" in line:
            version = line.strip()
            break

    # Turn the validator's OperationOutcome into our issue list
    entries = bundle.get("entry", [])
    issues = []
    for found in outcome.get("issue", []):
        where = (found.get("expression") or found.get("location") or [None])[0]
        place = where
        entry_match = re.match(r"Bundle\.entry\[(\d+)\]", where or "")
        if entry_match and int(entry_match[1]) < len(entries):
            place = f"{describe(entries[int(entry_match[1])])}: {where}"   # name the resource
        severity = "error" if found["severity"] in ("error", "fatal") else found["severity"]
        message = (found.get("details") or {}).get("text") or found.get("diagnostics") or ""
        issues.append(issue(severity, "hl7", message, place))

    has_errors = any(i["severity"] == "error" for i in issues)
    status = "invalid" if has_errors else "valid"
    description = f"{version} · FHIR {fhir.FHIR_VERSION} · {fhir.IG_PACKAGE} · terminology: {settings.fhir_tx_server}"
    return status, issues, description


# ---------------------------------------------------------------------------
# 3. Making and storing a record
# ---------------------------------------------------------------------------

def load_source(db: Session, user: User, source_type: str, source_id: int):
    """Load the approved source record and collect its data."""
    if source_type == "consultation":
        model = Encounter
    elif source_type == "prescription":
        model = Prescription
    else:
        model = ClinicalDocument

    item = get_or_404(db, model, source_id, user.hospital_id)
    if item.status != "approved":
        raise HTTPException(409, "Only approved records can be converted to FHIR")

    if source_type == "consultation":
        query = select(Prescription).where(Prescription.encounter_id == item.id, Prescription.status == "approved")
        prescriptions = db.scalars(query).all()
        return consultation_source(item, prescriptions)
    if source_type == "prescription":
        return prescription_source(item)
    return document_source(item)


def store_record(db: Session, user: User, source_type: str, source_id: int, request: Request | None = None) -> FhirRecord:
    """Make the FHIR bundle and save it. Making it again gives a new version."""
    content, patient, author, doctors, warnings = load_source(db, user, source_type, source_id)
    if author is None:
        raise HTTPException(422, "The record has no responsible doctor, so it cannot be authored in FHIR")

    query = select(FhirRecord).where(FhirRecord.source_type == source_type, FhirRecord.source_id == source_id)
    record = db.scalar(query)
    if record is None:
        record = FhirRecord(hospital_id=user.hospital_id, source_type=source_type, source_id=source_id, version=0)
    record.version += 1

    record.bundle = fhir.build_bundle(content, patient, user.hospital, author, doctors, record.version)
    record.patient_id = patient.id
    record.record_type = content.record_type
    record.title = content.title
    record.prechecks = prechecks(record.bundle, warnings)

    # A new version must be validated again
    record.validation_status = "not_validated"
    record.validation_issues = None
    record.validator = None
    record.validated_at = None
    record.generated_by_id = user.id
    record.generated_at = utcnow()

    db.add(record)
    db.flush()
    audit(db, user, "fhir.generate", "fhir_record", record.id,
          {"source": f"{source_type}/{source_id}", "record_type": record.record_type, "version": record.version},
          request)
    return record


@router.get("/records", response_model=Page[FhirRecordSummary])
def list_records(patient_id: int | None = None, validation_status: str | None = None, source_type: str | None = None,
                 paging: Paging = Depends(),
                 user: User = Depends(require("fhir:read")), db: Session = Depends(get_db)):
    query = select(FhirRecord).where(FhirRecord.hospital_id == user.hospital_id).order_by(FhirRecord.generated_at.desc())
    if patient_id:
        query = query.where(FhirRecord.patient_id == patient_id)
    if validation_status:
        query = query.where(FhirRecord.validation_status == validation_status)
    if source_type:
        query = query.where(FhirRecord.source_type == source_type)
    return paginate(db, query, paging)


@router.post("/records", response_model=FhirRecordOut, status_code=201)
def generate_record(body: FhirGenerate, request: Request, user: User = Depends(require("fhir:generate")),
                    db: Session = Depends(get_db)):
    record = store_record(db, user, body.source_type, body.source_id, request)
    db.commit()
    return record


@router.get("/records/{record_id}", response_model=FhirRecordOut)
def get_record(record_id: int, user: User = Depends(require("fhir:read")), db: Session = Depends(get_db)):
    return get_or_404(db, FhirRecord, record_id, user.hospital_id)


@router.post("/records/{record_id}/validate", response_model=FhirRecordOut)
def validate_record(record_id: int, request: Request, user: User = Depends(require("fhir:generate")),
                    db: Session = Depends(get_db)):
    record = get_or_404(db, FhirRecord, record_id, user.hospital_id)

    status, issues, validator = validate(record.bundle)
    record.validation_status = status
    record.validation_issues = issues
    record.validator = validator
    record.validated_at = utcnow()

    error_count = sum(1 for i in issues if i["severity"] == "error")
    audit(db, user, "fhir.validate", "fhir_record", record.id,
          {"status": status, "version": record.version, "errors": error_count}, request)
    db.commit()
    return record


@router.get("/records/{record_id}/download")
def download_record(record_id: int, request: Request, user: User = Depends(require("fhir:read")),
                    db: Session = Depends(get_db)):
    record = get_or_404(db, FhirRecord, record_id, user.hospital_id)
    audit(db, user, "fhir.download", "fhir_record", record.id, {"version": record.version}, request)
    db.commit()

    file_name = f"{record.record_type}-{record.source_type}-{record.source_id}-v{record.version}.json"
    headers = {"Content-Disposition": f'attachment; filename="{file_name}"'}
    return JSONResponse(record.bundle, media_type="application/fhir+json", headers=headers)
