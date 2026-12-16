"""
Clinical documents: upload a scanned/typed document, let OCR read it, review the fields, get it approved.

    GET  /api/documents                       -> list
    POST /api/documents                       -> upload a file (OCR runs in the background)
    GET  /api/documents/{id}                  -> one document with its extracted fields
    GET  /api/documents/{id}/file             -> the original file
    POST /api/documents/{id}/extract          -> run OCR again
    PUT  /api/documents/{id}                  -> save the staff's review
    POST /api/documents/{id}/submit           -> send for doctor approval
    POST /api/documents/{id}/approve          -> doctor approves (also makes the FHIR record)
    POST /api/documents/{id}/reject           -> doctor rejects
    POST /api/documents/{id}/cancel           -> cancel the document

Status flow:  draft -> pending_approval -> approved   (or rejected -> edit -> submit again, or cancelled)
"""
import logging
import re
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ocr import parser as ocr_parser
from app.config import settings
from app.database import SessionLocal, get_db
from app.ocr.extraction import (DOCX_TYPE, AIField, Extraction, ExtractionError, ReviewedRecord, blank_record, document_text,
                                iter_fields, read_text, refresh_status, to_reviewed, value)
from app.models import ClinicalDocument, Doctor, FhirRecord, Patient, User
from app.routers.fhir import store_record
from app.schemas import DocumentOut, DocumentSummary, DocumentUpdate, Page, ReasonRequest
from app.security import require
from app.services import (Paging, audit, commit, current_doctor, get_in_status, get_or_404, mark_approved,
                          name_similarity, paginate)

router = APIRouter(tags=["documents"])
log = logging.getLogger(__name__)

# Allowed file extensions: extension -> (content type, the bytes such a file starts with)
FILE_TYPES = {
    ".pdf": ("application/pdf", b"%PDF"),
    ".png": ("image/png", b"\x89PNG"),
    ".jpg": ("image/jpeg", b"\xff\xd8"),
    ".jpeg": ("image/jpeg", b"\xff\xd8"),
    ".gif": ("image/gif", b"GIF8"),
    ".webp": ("image/webp", b"RIFF"),
    ".docx": (DOCX_TYPE, b"PK"),
    ".txt": ("text/plain", b""),
}

ISO_DATE = r"\d{4}-\d{2}-\d{2}"                  # 2026-01-05
PARTIAL_DATE = r"\d{4}(-\d{2}(-\d{2})?)?"        # 2026, 2026-01 or 2026-01-05


def run_extraction(document_id: int, user_id: int) -> None:
    """Background job: read the text of the file and split it into fields (runs after the upload request)."""
    with SessionLocal() as db:
        doc = db.get(ClinicalDocument, document_id)
        try:
            data = (settings.upload_dir / doc.storage_name).read_bytes()

            # 1. OCR.space reads the text, 2. rules split it into fields (staff review every value later)
            doc.text = read_text(data, doc.content_type)
            extraction = Extraction[AIField].model_validate(ocr_parser.parse(doc.text))
            record = to_reviewed(extraction)

            if doc.content_type == "application/pdf" or doc.content_type.startswith("image/"):
                doc.ai_model = "OCR.space + rules"
            else:
                doc.ai_model = "Rules"
            doc.ai_output = record.model_dump(mode="json")
            doc.data = doc.ai_output
            doc.document_type = record.document_type
            doc.extraction_status = "completed"
            doc.extraction_error = None
        except Exception as exc:
            if not isinstance(exc, ExtractionError):
                log.exception("Unexpected extraction failure for document %s", document_id)
            doc.extraction_status = "failed"
            doc.extraction_error = str(exc)[:500]
            # Give staff an empty form to fill in by hand
            doc.data = doc.data or blank_record(doc.document_type).model_dump(mode="json")

        audit(db, db.get(User, user_id), "document.extract", "document", doc.id,
              {"status": doc.extraction_status, "model": doc.ai_model})
        db.commit()


def _has_medicine(record: ReviewedRecord) -> bool:
    for m in record.medications:
        if value(m.name) and (value(m.dosage) or value(m.frequency)):
            return True
    return False


def _has_lab_result(record: ReviewedRecord) -> bool:
    for r in record.lab_results:
        if value(r.test_name) and value(r.value):
            return True
    return False


def _has_dated_vaccine(record: ReviewedRecord) -> bool:
    for i in record.immunizations:
        if value(i.vaccine) and re.fullmatch(PARTIAL_DATE, value(i.date) or ""):
            return True
    return False


def _has_measurement(record: ReviewedRecord) -> bool:
    for v in record.vitals:
        if value(v.name) and value(v.value):
            return True
    return False


def requirements(doc: ClinicalDocument, record: ReviewedRecord | None) -> list[str]:
    """What still has to be done before the document can be submitted (empty list = ready)."""
    needs = []
    if doc.patient_id is None:
        needs.append("Link the document to a registered patient")
    if doc.author_doctor_id is None:
        needs.append("Select the doctor responsible for this record")
    if record is None:
        needs.append("Wait for extraction to finish")
        return needs

    uncertain = 0
    for _path, field in iter_fields(record):
        if field.status == "uncertain" and field.review == "pending":
            uncertain += 1
    if uncertain:
        needs.append(f"Accept, edit or reject {uncertain} low-confidence field(s)")

    # What each document type must contain
    kind = doc.document_type
    enc = record.encounter
    if kind == "prescription" and not _has_medicine(record):
        needs.append("Add at least one medicine with its dosage or frequency")
    if kind == "lab_report":
        if not _has_lab_result(record):
            needs.append("Add at least one laboratory result with a value")
        if not value(record.report_conclusion):
            needs.append("Enter the report conclusion (required by the ABDM DiagnosticReport profile)")
    if kind == "opd_consultation":
        visit_date = value(enc.visit_date) or value(record.document_date) or ""
        if not re.fullmatch(ISO_DATE, visit_date):
            needs.append("Enter the visit date as YYYY-MM-DD")
    if kind == "discharge_summary" and not re.fullmatch(ISO_DATE, value(enc.admission_date) or ""):
        needs.append("Enter the admission date as YYYY-MM-DD")
    if kind == "immunization" and not _has_dated_vaccine(record):
        needs.append("Add at least one vaccine with a date (YYYY, YYYY-MM or YYYY-MM-DD)")
    if kind == "wellness" and not _has_measurement(record):
        needs.append("Add at least one measurement")
    return needs


def patient_warnings(doc: ClinicalDocument, record: ReviewedRecord | None) -> list[str]:
    """Warn when the name, mobile or gender on the document differ from the linked patient."""
    if not (record and doc.patient):
        return []
    warnings = []
    on_document = record.patient
    registered = doc.patient

    name = value(on_document.name)
    if name and name_similarity(name, registered.full_name) < 0.85:
        warnings.append(f"Name on document '{name}' differs from the registered patient '{registered.full_name}'")

    digits = re.sub(r"\D", "", value(on_document.mobile) or "")
    mobile = digits[-10:]   # last 10 digits (drops +91)
    if mobile and mobile != registered.mobile:
        warnings.append(f"Mobile on document {mobile} differs from the registered {registered.mobile}")

    gender = (value(on_document.gender) or "").strip().upper()[:1]
    if gender in ("M", "F") and gender != registered.gender:
        warnings.append(f"Gender on document '{value(on_document.gender)}' differs from the registered patient")
    return warnings


def document_out(db: Session, doc: ClinicalDocument) -> dict:
    """A document for the screen: its data plus requirements, review counts and warnings."""
    record = None
    fields = []
    if doc.data:
        record = ReviewedRecord.model_validate(doc.data)
        fields = [field for _path, field in iter_fields(record)]

    counts = {"with_value": 0, "ai": 0, "manual": 0, "uncertain_pending": 0, "rejected": 0}
    for f in fields:
        if f.value is not None and f.review != "rejected":
            counts["with_value"] += 1
        if f.source == "ai" and f.value is not None:
            counts["ai"] += 1
        if f.source == "manual" and f.value is not None:
            counts["manual"] += 1
        if f.status == "uncertain" and f.review == "pending":
            counts["uncertain_pending"] += 1
        if f.review == "rejected":
            counts["rejected"] += 1

    query = select(FhirRecord.id).where(FhirRecord.source_type == "document", FhirRecord.source_id == doc.id)
    fhir_id = db.scalar(query)

    out = DocumentOut.model_validate(doc).model_dump()
    out["requirements"] = requirements(doc, record)
    out["review_counts"] = counts
    out["fhir_record_id"] = fhir_id
    out["warnings"] = patient_warnings(doc, record)
    return out


def apply_provenance(doc: ClinicalDocument, record: ReviewedRecord) -> ReviewedRecord:
    """Mark the fields staff changed: a changed AI value becomes a "manual" (edited) value."""
    original = {}
    if doc.ai_output:
        original = dict(iter_fields(ReviewedRecord.model_validate(doc.ai_output)))

    for path, f in iter_fields(record):
        ai_field = original.get(path)
        if f.source == "ai" and (ai_field is None or ai_field.value != f.value):
            f.source = "manual"
            f.confidence = None
            f.evidence = None
        if f.source == "manual" and f.value is not None and f.review != "rejected":
            f.review = "edited"
    return refresh_status(record)


@router.get("/documents", response_model=Page[DocumentSummary])
def list_documents(status: str | None = None, patient_id: int | None = None,
                   paging: Paging = Depends(),
                   user: User = Depends(require("document:read")), db: Session = Depends(get_db)):
    query = (select(ClinicalDocument)
             .where(ClinicalDocument.hospital_id == user.hospital_id)
             .order_by(ClinicalDocument.id.desc()))
    if status:
        query = query.where(ClinicalDocument.status.in_(status.split(",")))   # e.g. ?status=draft,rejected
    if patient_id:
        query = query.where(ClinicalDocument.patient_id == patient_id)
    return paginate(db, query, paging)


@router.post("/documents", response_model=DocumentOut, status_code=201)
def upload_document(background: BackgroundTasks, request: Request, file: UploadFile = File(...),
                    patient_id: int | None = Form(None), user: User = Depends(require("document:write")),
                    db: Session = Depends(get_db)):
    # 1. Check the file type and size
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in FILE_TYPES:
        raise HTTPException(415, "Supported files: PDF (including scanned), JPG, PNG, GIF, WEBP, DOCX and TXT")
    content_type, magic = FILE_TYPES[suffix]

    max_bytes = settings.max_upload_mb * 1024 * 1024
    data = file.file.read(max_bytes + 1)   # read one byte more, to notice files that are too big
    if len(data) > max_bytes:
        raise HTTPException(413, f"Files must be {settings.max_upload_mb} MB or smaller")
    if not data or not data.startswith(magic):
        raise HTTPException(415, f"The file content does not look like a {suffix} file")

    # 2. Text documents (DOCX/TXT) can be read right away
    try:
        text = document_text(data, content_type)
    except Exception:
        raise HTTPException(415, "The DOCX file could not be read")

    if patient_id:
        get_or_404(db, Patient, patient_id, user.hospital_id)

    # 3. Save the file under a random name
    storage_name = f"{uuid4().hex}{suffix}"
    settings.upload_dir.mkdir(parents=True, exist_ok=True)
    (settings.upload_dir / storage_name).write_bytes(data)

    doc = ClinicalDocument(hospital_id=user.hospital_id, patient_id=patient_id, file_name=Path(file.filename).name[:255],
                           content_type=content_type, file_size=len(data), storage_name=storage_name, text=text,
                           created_by_id=user.id, status="draft")
    db.add(doc)
    db.flush()
    audit(db, user, "document.upload", "document", doc.id, {"type": suffix, "size": len(data)}, request)
    db.commit()

    # 4. OCR runs after the response has been sent
    background.add_task(run_extraction, doc.id, user.id)
    return document_out(db, doc)


@router.get("/documents/{document_id}", response_model=DocumentOut)
def get_document(document_id: int, request: Request, user: User = Depends(require("document:read")),
                 db: Session = Depends(get_db)):
    doc = get_or_404(db, ClinicalDocument, document_id, user.hospital_id)
    audit(db, user, "document.view", "document", doc.id, request=request)
    db.commit()
    return document_out(db, doc)


@router.get("/documents/{document_id}/file")
def document_file(document_id: int, user: User = Depends(require("document:read")), db: Session = Depends(get_db)):
    doc = get_or_404(db, ClinicalDocument, document_id, user.hospital_id)
    return FileResponse(settings.upload_dir / doc.storage_name, media_type=doc.content_type, filename=doc.file_name,
                        content_disposition_type="inline")


@router.post("/documents/{document_id}/extract", response_model=DocumentOut)
def retry_extraction(document_id: int, background: BackgroundTasks, user: User = Depends(require("document:write")),
                     db: Session = Depends(get_db)):
    doc = get_in_status(db, ClinicalDocument, document_id, user.hospital_id,
                        "draft", "rejected", action="extract again")
    if doc.ai_output and doc.data != doc.ai_output:
        raise HTTPException(409, "The record has already been reviewed; re-extracting would discard those changes")

    doc.extraction_status = "pending"
    doc.extraction_error = None
    doc.data = None
    doc.ai_output = None
    db.commit()
    background.add_task(run_extraction, doc.id, user.id)
    return document_out(db, doc)


@router.put("/documents/{document_id}", response_model=DocumentOut)
def save_review(document_id: int, body: DocumentUpdate, request: Request,
                user: User = Depends(require("document:write")), db: Session = Depends(get_db)):
    doc = get_in_status(db, ClinicalDocument, document_id, user.hospital_id,
                        "draft", "rejected", action="edit document")
    changes = sorted(body.model_fields_set)   # the fields that were sent

    if "patient_id" in body.model_fields_set:
        if body.patient_id:
            doc.patient_id = get_or_404(db, Patient, body.patient_id, user.hospital_id).id
        else:
            doc.patient_id = body.patient_id   # empty: remove the link
    if "author_doctor_id" in body.model_fields_set:
        if body.author_doctor_id:
            doc.author_doctor_id = get_or_404(db, Doctor, body.author_doctor_id, user.hospital_id).id
        else:
            doc.author_doctor_id = body.author_doctor_id
    if body.document_type:
        doc.document_type = body.document_type
    if body.data is not None:
        record = apply_provenance(doc, ReviewedRecord.model_validate(body.data))
        record.document_type = doc.document_type
        doc.data = record.model_dump(mode="json")

    doc.status = "draft"   # an edited (rejected) document goes back to draft
    audit(db, user, "document.review", "document", doc.id, {"changed": changes}, request)
    return document_out(db, commit(db, doc))


@router.post("/documents/{document_id}/submit", response_model=DocumentOut)
def submit_document(document_id: int, request: Request, user: User = Depends(require("document:write")),
                    db: Session = Depends(get_db)):
    doc = get_in_status(db, ClinicalDocument, document_id, user.hospital_id,
                        "draft", "rejected", action="submit document")
    record = ReviewedRecord.model_validate(doc.data) if doc.data else None
    needs = requirements(doc, record)
    if needs:
        raise HTTPException(422, {"message": "The document is not ready for approval", "requirements": needs})

    doc.status = "pending_approval"
    doc.status_reason = None
    audit(db, user, "document.submit", "document", doc.id, request=request)
    db.commit()
    return document_out(db, doc)


@router.post("/documents/{document_id}/approve", response_model=DocumentOut)
def approve_document(document_id: int, request: Request, user: User = Depends(require("document:approve")),
                     db: Session = Depends(get_db)):
    doc = get_in_status(db, ClinicalDocument, document_id, user.hospital_id,
                        "pending_approval", action="approve document")
    doctor = current_doctor(db, user)
    mark_approved(doc, user)
    doc.approved_by_doctor = doctor
    db.flush()
    audit(db, user, "document.approve", "document", doc.id, request=request)
    store_record(db, user, "document", doc.id, request)   # make the FHIR record
    db.commit()
    return document_out(db, doc)


@router.post("/documents/{document_id}/reject", response_model=DocumentOut)
def reject_document(document_id: int, body: ReasonRequest, request: Request,
                    user: User = Depends(require("document:approve")), db: Session = Depends(get_db)):
    doc = get_in_status(db, ClinicalDocument, document_id, user.hospital_id,
                        "pending_approval", action="reject document")
    current_doctor(db, user)   # only doctors may reject
    doc.status = "rejected"
    doc.status_reason = body.reason
    audit(db, user, "document.reject", "document", doc.id, {"reason": body.reason}, request)
    db.commit()
    return document_out(db, doc)


@router.post("/documents/{document_id}/cancel", response_model=DocumentOut)
def cancel_document(document_id: int, body: ReasonRequest, request: Request,
                    user: User = Depends(require("document:write")), db: Session = Depends(get_db)):
    doc = get_in_status(db, ClinicalDocument, document_id, user.hospital_id,
                        "draft", "pending_approval", "rejected", action="cancel document")
    doc.status = "cancelled"
    doc.status_reason = body.reason
    audit(db, user, "document.cancel", "document", doc.id, {"reason": body.reason}, request)
    db.commit()
    return document_out(db, doc)
