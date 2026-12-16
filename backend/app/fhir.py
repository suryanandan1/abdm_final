"""
Builds ABDM (NRCeS) FHIR R4 document bundles from our clinical data.

A FHIR "document bundle" is one JSON object that holds a list of resources:
    Composition  -> the table of contents (sections that point to the other resources)
    Patient, Practitioner(s), PractitionerRole, Organization
    Encounter, Condition, Observation, MedicationRequest, DiagnosticReport, ... (the clinical data)

Every resource gets a stable id (uid) made from the record key, so building the same record again gives the
same ids. Resources point to each other with references like {"reference": "urn:uuid:<id>"}.

Main entry point: build_bundle(content, patient, hospital, author_doctor, other_doctors, version)
"""
from datetime import date, datetime, timezone
from html import escape
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel

from app.models import Doctor, Hospital, Patient
from app.schemas import FREQUENCIES, ROUTES, VITAL_SIGNS

FHIR_VERSION = "4.0.1"
IG_PACKAGE = "ndhm.in#6.5.0"   # the ABDM implementation guide used by the validator

# Code system / profile web addresses
NRCES = "https://nrces.in/ndhm/fhir/r4/StructureDefinition/"
SNOMED = "http://snomed.info/sct"
LOINC = "http://loinc.org"
UCUM = "http://unitsofmeasure.org"
ICD10 = "http://hl7.org/fhir/sid/icd-10"
HL7 = "http://terminology.hl7.org/CodeSystem/"

# Official LOINC names that differ from the names we show
LOINC_DISPLAY = {"2708-6": "Oxygen saturation in Arterial blood",
                 "85354-9": "Blood pressure panel with all children optional"}

RecordType = Literal["OPConsultRecord", "PrescriptionRecord", "DiagnosticReportRecord", "DischargeSummaryRecord",
                     "ImmunizationRecord", "WellnessRecord", "HealthDocumentRecord"]


class ClinicalContent(BaseModel):
    """Everything that goes into one record, collected by routers/fhir.py (or the demo scripts)."""
    record_type: RecordType
    key: str                        # unique key of the record, e.g. "consultation-12"
    title: str
    date: datetime
    encounter: dict | None = None   # {"start", "end", "reason", "status", "inpatient"}
    conditions: list[dict] = []
    allergies: list[dict] = []
    observations: list[dict] = []
    medications: list[dict] = []
    orders: list[dict] = []
    reports: list[dict] = []
    immunizations: list[dict] = []
    attachment: dict | None = None  # the original file: {"content_type", "data" (base64), "title"}
    text: dict = {}                 # free text: chief_complaint, history, plan, notes, ...


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def uid(kind: str, key) -> str:
    """A stable id: the same kind and key always give the same id."""
    return str(uuid5(NAMESPACE_URL, f"abdm-hospital/{kind}/{key}"))


def ref(res: dict, display: str | None = None, typed: bool = False) -> dict:
    """A reference to another resource, e.g. {"reference": "urn:uuid:...", "display": "Dr. Rao"}."""
    out = {"reference": f"urn:uuid:{res['id']}"}
    if typed:
        out["type"] = res["resourceType"]
    if display:
        out["display"] = display
    return out


def coded(system: str, code: str, display: str, text: str | None = None) -> dict:
    """A FHIR CodeableConcept with one coding."""
    return {"coding": [{"system": system, "code": code, "display": display}], "text": text or display}


def iso(value) -> str | None:
    """datetime/date -> ISO text (times without a time zone are taken as UTC). Other values are returned as they are."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat(timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    return value


def narrative(text: str) -> dict:
    """The human-readable HTML part of a resource: one <p> per line."""
    paragraphs = ""
    for line in text.splitlines():
        if line.strip():
            paragraphs += f"<p>{escape(line)}</p>"
    if not paragraphs:
        paragraphs = "<p/>"
    return {"status": "generated", "div": f'<div xmlns="http://www.w3.org/1999/xhtml">{paragraphs}</div>'}


def _without_empty(data: dict) -> dict:
    """Remove keys whose value is None, "", [] or {} (FHIR does not allow empty elements)."""
    result = {}
    for key, item in data.items():
        if item not in (None, "", [], {}):
            result[key] = item
    return result


def resource(rtype: str, rid: str, profile: str | None, summary: str, **fields) -> dict:
    """A FHIR resource: type, id, ABDM profile, readable summary, then the given fields."""
    res = {"resourceType": rtype, "id": rid}
    res["meta"] = {"profile": [NRCES + profile]} if profile else None
    res["text"] = narrative(summary)
    res.update(fields)
    return _without_empty(res)


def identifier(code: str, display: str, system: str, value: str, code_system: str = HL7 + "v2-0203") -> dict:
    return {"type": {"coding": [{"system": code_system, "code": code, "display": display}]}, "system": system,
            "value": value}


def local(h: Hospital, what: str) -> str:
    """Our own identifier system, e.g. 'urn:abdm-hospital:cgh:patient'."""
    return f"urn:abdm-hospital:{h.code.lower()}:{what}"


# ---------------------------------------------------------------------------
# Who: organization, patient, practitioner
# ---------------------------------------------------------------------------

def organization(h: Hospital) -> dict:
    if h.hfr_id:
        ident = identifier("PRN", "Provider number", "https://facility.ndhm.gov.in", h.hfr_id)
    else:
        ident = identifier("XX", "Organization identifier", local(h, "organization"), h.code)

    telecom = None
    if h.phone:
        telecom = [{"system": "phone", "value": h.phone, "use": "work"}]

    return resource("Organization", uid("organization", h.id), "Organization", h.name, identifier=[ident], name=h.name,
                    telecom=telecom)


GENDERS = {"M": "male", "F": "female", "O": "other", "U": "unknown"}


def patient(p: Patient, h: Hospital) -> dict:
    ids = [identifier("MR", "Medical record number", local(h, "patient"), p.patient_code)]
    if p.abha_verified and p.abha_number:
        n = p.abha_number
        abha_number = f"{n[:2]}-{n[2:6]}-{n[6:10]}-{n[10:]}"   # 12345678901234 -> 12-3456-7890-1234
        ids.append(identifier("ABHA", "Ayushman Bharat Health Account (ABHA) ID", "https://healthid.ndhm.gov.in",
                              abha_number, "https://nrces.in/ndhm/fhir/r4/CodeSystem/ndhm-identifier-type-code"))

    return resource("Patient", uid("patient", p.id), "Patient", f"{p.full_name}, {p.patient_code}",
                    identifier=ids,
                    name=[{"text": p.full_name}],
                    telecom=[{"system": "phone", "value": f"+91{p.mobile}", "use": "mobile"}],
                    gender=GENDERS[p.gender],
                    birthDate=iso(p.date_of_birth) or str(p.year_of_birth))


def practitioner(d: Doctor, h: Hospital) -> dict:
    ids = []
    if d.hpr_id:
        ids.append(identifier("MD", "Medical License number", "https://doctor.ndhm.gov.in", d.hpr_id))
    ids.append(identifier("MD", "Medical License number", local(h, "medical-registration"), d.registration_number))

    qualification = None
    if d.qualification:
        qualification = [{"code": {"text": d.qualification}}]

    return resource("Practitioner", uid("practitioner", d.id), "Practitioner", d.full_name, identifier=ids,
                    name=[{"text": d.full_name}], qualification=qualification)


# ---------------------------------------------------------------------------
# What: the Builder makes the clinical resources of one record
# ---------------------------------------------------------------------------

def _note(text: str | None) -> list | None:
    """[{"text": ...}] or None"""
    if text:
        return [{"text": text}]
    return None


class Builder:
    """Collects the resources of one record in self.resources (in the order they are made)."""

    def __init__(self, c: ClinicalContent, p: Patient, h: Hospital, author: Doctor, doctors: list[Doctor]):
        self.c = c
        self.h = h
        self.resources = []
        self.encounter = None
        self.org = organization(h)
        self.patient = patient(p, h)

        # {doctor id: Practitioner resource}; the author comes first
        self.doctors = {}
        for doctor in [author, *doctors]:
            self.doctors[doctor.id] = practitioner(doctor, h)
        self.author = self.doctors[author.id]
        self.author_name = author.full_name

        specialty = None
        if author.specialization:
            specialty = [{"text": author.specialization}]
        self.role = resource("PractitionerRole", uid("practitioner-role", author.id), "PractitionerRole",
                             f"{author.full_name} at {h.name}", practitioner=ref(self.author, author.full_name),
                             organization=ref(self.org, h.name), specialty=specialty)

        if c.encounter:
            self.encounter = self._make_encounter(c.encounter, author)

    def _make_encounter(self, e: dict, author: Doctor) -> dict:
        if e.get("inpatient"):
            class_code, class_display, summary = "IMP", "inpatient encounter", "Inpatient visit"
        else:
            class_code, class_display, summary = "AMB", "ambulatory", "Outpatient visit"

        period = {}
        for key in ("start", "end"):
            if e.get(key):
                period[key] = iso(e[key])

        reason = None
        if e.get("reason"):
            reason = [{"text": e["reason"]}]

        fields = {
            "identifier": [{"system": local(self.h, "encounter"), "value": self.c.key}],
            "status": e.get("status", "finished"),
            # "class" is a Python keyword, so this field is passed through a dict
            "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": class_code,
                      "display": class_display},
            **self.subject(),
            "participant": [{"individual": ref(self.role, author.full_name)}],
            "period": period,
            "serviceProvider": ref(self.org, self.h.name),
            "reasonCode": reason,
        }
        return self.add("Encounter", "encounter", 0, "Encounter", summary, **fields)

    def add(self, rtype: str, kind: str, index, profile: str | None, summary: str, **fields) -> dict:
        """Make a resource, remember it and return it."""
        new = resource(rtype, uid(kind, f"{self.c.key}/{index}"), profile, summary, **fields)
        self.resources.append(new)
        return new

    def subject(self, field: str = "subject") -> dict:
        """{"subject": <patient>, "encounter": <encounter>}, used by most clinical resources."""
        about = {field: ref(self.patient, self.patient["name"][0]["text"])}
        if self.encounter:
            about["encounter"] = ref(self.encounter)
        return about

    # --- Diagnoses -------------------------------------------------------

    def conditions(self) -> list[dict]:
        result = []
        for i, x in enumerate(self.c.conditions):
            clinical = x.get("clinical_status", "active")
            verification = x.get("verification", "provisional")
            if x.get("icd10"):
                icd_code, icd_display = x["icd10"]
                code = {"coding": [{"system": ICD10, "code": icd_code, "display": icd_display}], "text": x["text"]}
            else:
                code = {"text": x["text"]}

            result.append(self.add(
                "Condition", "condition", i, "Condition", x["text"],
                **self.subject(),
                recordedDate=iso(self.c.date),
                clinicalStatus=coded(HL7 + "condition-clinical", clinical, clinical.capitalize()),
                verificationStatus=coded(HL7 + "condition-ver-status", verification, verification.capitalize()),
                code=code,
                onsetDateTime=iso(x.get("onset")),
                note=_note(x.get("note"))))
        return result

    # --- Allergies -------------------------------------------------------

    def allergies(self) -> list[dict]:
        result = []
        for i, a in enumerate(self.c.allergies):
            reaction = None
            if a.get("reaction"):
                reaction = [{"manifestation": [{"text": a["reaction"]}]}]
            result.append(self.add(
                "AllergyIntolerance", "allergy", i, "AllergyIntolerance", a["text"],
                **self.subject("patient"),
                clinicalStatus=coded(HL7 + "allergyintolerance-clinical", "active", "Active"),
                verificationStatus=coded(HL7 + "allergyintolerance-verification", "unconfirmed", "Unconfirmed"),
                code={"text": a["text"]},
                recordedDate=iso(self.c.date),
                recorder=ref(self.author),
                reaction=reaction))
        return result

    # --- Vital signs and other measurements -------------------------------

    def observations(self, wellness: bool = False) -> list[dict]:
        if self.c.encounter:
            when = iso(self.c.encounter["start"])
        else:
            when = iso(self.c.date)

        # Known vital signs that have a value: {"weight": {...}, "pulse": {...}}
        vitals = {}
        for o in self.c.observations:
            if o.get("key") in VITAL_SIGNS and o.get("value") is not None:
                vitals[o["key"]] = o

        def quantity(key: str) -> dict:
            unit = VITAL_SIGNS[key][2]
            return {"value": vitals[key]["value"], "unit": unit, "system": UCUM, "code": unit}

        def vital(key: str, name: str, loinc: str, **value) -> dict:
            # Wellness records use the ABDM vital-sign / body-measurement profiles
            if not wellness:
                profile = "Observation"
            elif key in ("weight", "height"):
                profile = "ObservationBodyMeasurement"
            else:
                profile = "ObservationVitalSigns"
            return self.add("Observation", "vital", key, profile, name, status="final", **self.subject(),
                            category=[coded(HL7 + "observation-category", "vital-signs", "Vital Signs")],
                            code=coded(LOINC, loinc, LOINC_DISPLAY.get(loinc, name), name),
                            effectiveDateTime=when, performer=[ref(self.author)], **value)

        result = []

        # 1. One Observation per vital sign (in the order of VITAL_SIGNS), except blood pressure
        for key, (name, loinc, *_rest) in VITAL_SIGNS.items():
            if key in vitals and not key.endswith("_bp"):
                result.append(vital(key, name, loinc, valueQuantity=quantity(key)))

        # 2. Blood pressure: one Observation with systolic and diastolic as components
        bp_keys = [key for key in ("systolic_bp", "diastolic_bp") if key in vitals]
        if bp_keys:
            components = []
            for key in bp_keys:
                components.append({"code": coded(LOINC, VITAL_SIGNS[key][1], VITAL_SIGNS[key][0]),
                                   "valueQuantity": quantity(key)})
            result.append(vital("bp", "Blood pressure", "85354-9", component=components))

        # 3. Any other measurement (from documents)
        others = [o for o in self.c.observations if o.get("key") not in vitals]
        for i, o in enumerate(others):
            if o.get("value") is not None:
                quantity_value = {"value": o["value"]}
                if o.get("unit"):
                    quantity_value["unit"] = o["unit"]
                value = {"valueQuantity": quantity_value}
            else:
                value = {"valueString": o.get("value_text")}
            result.append(self.add("Observation", "observation", i, "Observation", o["name"], status="final",
                                   code={"text": o["name"]}, **self.subject(), effectiveDateTime=when,
                                   performer=[ref(self.author)], **value))
        return result

    # --- Medicines ---------------------------------------------------------

    def _dosage(self, m: dict) -> dict:
        """The dosage instruction of a medicine, e.g. text "1 tablet twice daily for 5 days" plus timing and route."""
        freq = FREQUENCIES.get(m.get("frequency"))   # (label, timing) or None
        days = m.get("duration_days")

        parts = [m.get("dosage")]
        parts.append(freq[0].lower() if freq else m.get("frequency_text"))
        parts.append(f"for {days} days" if days else m.get("duration_text"))
        text = " ".join(part for part in parts if part)
        dosage = {"text": text or m.get("instructions") or m["name"]}

        if freq and freq[1] is None:
            dosage["asNeededBoolean"] = True   # SOS / as needed
        elif freq:
            repeat = dict(freq[1])
            if days:
                repeat["boundsDuration"] = {"value": days, "unit": "days", "system": UCUM, "code": "d"}
            dosage["timing"] = {"repeat": repeat}

        route = ROUTES.get(m.get("route"))
        if route:
            dosage["route"] = coded(SNOMED, route[1], route[2], route[0])
        if m.get("instructions"):
            dosage["patientInstruction"] = m["instructions"]
        return dosage

    def medications(self) -> list[dict]:
        result = []
        for i, m in enumerate(self.c.medications):
            dosage = self._dosage(m)
            dispense = None
            if m.get("quantity"):
                dispense = {"quantity": {"value": m["quantity"]}}
            result.append(self.add(
                "MedicationRequest", "medication", i, "MedicationRequest", f"{m['name']}: {dosage['text']}",
                status="active",
                intent="order",
                medicationCodeableConcept={"text": m["name"]},
                **self.subject(),
                authoredOn=iso(self.c.date.date()),
                requester=ref(self.author, self.author_name),
                dosageInstruction=[dosage],
                dispenseRequest=dispense))
        return result

    # --- Test orders and lab reports --------------------------------------

    def orders(self) -> list[dict]:
        result = []
        for i, o in enumerate(self.c.orders):
            doctor = self.doctors.get(o.get("requester"), self.author)
            result.append(self.add(
                "ServiceRequest", "order", i, "ServiceRequest", o["name"],
                status=o.get("status", "active"),
                intent="order",
                priority=o.get("priority", "routine"),
                code={"text": o["name"]},
                **self.subject(),
                authoredOn=iso(o.get("authored")),
                requester=ref(doctor, doctor["name"][0]["text"]),
                note=_note(o.get("note"))))
        return result

    def _lab_result(self, report_index: int, result_index: int, r: dict, x: dict) -> dict:
        """One lab result (Observation) of a report."""
        flags = {"N": "Normal", "L": "Low", "H": "High", "A": "Abnormal"}
        unit = {"unit": x["unit"]} if x.get("unit") else {}

        # Reference range: low / high numbers and/or a text
        limits = {}
        for k in ("low", "high"):
            if x.get(f"ref_{k}") is not None:
                limits[k] = {"value": x[f"ref_{k}"], **unit}
        if x.get("ref_text"):
            limits["text"] = x["ref_text"]

        if x.get("loinc"):
            code = {"coding": [x["loinc"]], "text": x["name"]}
        else:
            code = {"text": x["name"]}

        if x.get("value_num") is not None:
            value = {"valueQuantity": {"value": x["value_num"], **unit}}
        else:
            value = {"valueString": x["value"]}

        flag = x.get("interpretation")
        interpretation = None
        if flag:
            interpretation = [coded(HL7 + "v3-ObservationInterpretation", flag, flags[flag])]

        return self.add(
            "Observation", "lab-result", f"{report_index}/{result_index}", "Observation",
            f"{x['name']}: {x['value']} {x.get('unit') or ''}",
            status="final",
            category=[coded(HL7 + "observation-category", "laboratory", "Laboratory")],
            code=code,
            **self.subject(),
            effectiveDateTime=iso(r.get("effective")),
            performer=[ref(self.org, self.h.name)],
            **value,
            interpretation=interpretation,
            referenceRange=[limits] if limits else None)

    def reports(self, orders: list[dict]) -> list[dict]:
        result = []
        for i, r in enumerate(self.c.reports):
            observations = []
            for j, x in enumerate(r["results"]):
                observations.append(self._lab_result(i, j, r, x))

            interpreter = self.doctors.get(r.get("interpreter"))
            interpreters = None
            if interpreter:
                interpreters = [ref(interpreter, interpreter["name"][0]["text"])]

            if r.get("loinc"):
                code = {"coding": [r["loinc"]], "text": r["name"]}
            else:
                code = {"text": r["name"]}

            result.append(self.add(
                "DiagnosticReport", "diagnostic-report", i, "DiagnosticReportLab", r["name"],
                status="final",
                basedOn=[ref(o) for o in orders],
                category=[coded(SNOMED, "15220000", "Laboratory test")],
                code=code,
                **self.subject(),
                effectiveDateTime=iso(r.get("effective")),
                issued=iso(r.get("issued")),
                performer=[ref(self.org, self.h.name)],
                result=[ref(o) for o in observations],
                conclusion=r.get("conclusion"),
                resultsInterpreter=interpreters))
        return result

    # --- Vaccinations --------------------------------------------------------

    def immunizations(self) -> list[dict]:
        result = []
        for i, im in enumerate(self.c.immunizations):
            protocol = None
            if im.get("dose_number"):
                protocol = [{"doseNumberPositiveInt": im["dose_number"]}]
            result.append(self.add(
                "Immunization", "immunization", i, "Immunization", im["vaccine"],
                status="completed",
                vaccineCode={"text": im["vaccine"]},
                **self.subject("patient"),
                occurrenceDateTime=im.get("occurrence"),
                primarySource=False,
                lotNumber=im.get("lot_number"),
                protocolApplied=protocol))
        return result

    # --- The original file ----------------------------------------------------

    def attachment(self, binary: bool = False) -> list[dict]:
        """The original file, as a Binary (prescriptions) or a DocumentReference (all others)."""
        a = self.c.attachment
        if not a:
            return []

        if binary:
            new = {"resourceType": "Binary", "id": uid("binary", f"{self.c.key}/0"),
                   "meta": {"profile": [NRCES + "Binary"]}, "contentType": a["content_type"], "data": a["data"]}
            self.resources.append(new)
            return [new]

        context = None
        if self.encounter:
            context = {"encounter": [ref(self.encounter)]}
        document = self.add(
            "DocumentReference", "document-reference", 0, "DocumentReference", a["title"],
            status="current",
            docStatus="final",
            type={"text": a["title"]},
            subject=self.subject()["subject"],
            date=iso(self.c.date),
            author=[ref(self.author)],
            custodian=ref(self.org),
            content=[{"attachment": {"contentType": a["content_type"], "data": a["data"], "title": a["title"]}}],
            context=context)
        return [document]


# ---------------------------------------------------------------------------
# The Composition (table of contents) and the bundle
# ---------------------------------------------------------------------------

# Record type -> SNOMED code and name of the document type
COMPOSITION_TYPES = {
    "OPConsultRecord": ("371530004", "Clinical consultation report"),
    "PrescriptionRecord": ("440545006", "Prescription record"),
    "DiagnosticReportRecord": ("721981007", "Diagnostic studies report"),
    "DischargeSummaryRecord": ("373942005", "Discharge summary"),
    "ImmunizationRecord": ("41000179103", "Immunization record"),
    "HealthDocumentRecord": ("419891008", "Record artifact"),
}

# Labels for the free-text parts
LABELS = {"chief_complaint": "Chief complaint", "history": "History", "plan": "Plan", "follow_up": "Follow-up",
          "notes": "Notes", "hospital_course": "Hospital course"}


def section(title: str, code: tuple | None, entries: list | None = None, text: str | None = None) -> dict | None:
    """A Composition section pointing to its resources. Empty sections (no entries, no text) give None."""
    if not entries and not text:
        return None
    out = {"title": title}
    if code:
        out["code"] = {"coding": [{"system": SNOMED, "code": code[0], "display": code[1]}]}
    if entries:
        out["entry"] = [ref(e, typed=True) for e in entries]
    if text:
        out["text"] = narrative(text)
    return out


def build_sections(b: Builder) -> list[dict | None]:
    """The sections of the record. The resources are made here, in this order."""
    c = b.c
    kind = c.record_type

    def text(*keys: str) -> str | None:
        """Free-text parts as 'Label: text' lines, e.g. text("plan", "notes")."""
        lines = []
        for key in keys:
            if c.text.get(key):
                lines.append(f"{LABELS[key]}: {c.text[key]}")
        return "\n".join(lines) or None

    # --- OP consultation and discharge summary ---
    if kind == "OPConsultRecord":
        orders = b.orders()
        return [
            section("Chief complaints", ("422843007", "Chief complaint section"), b.conditions(),
                    text("chief_complaint", "history")),
            section("Allergies", ("722446000", "Allergy record"), b.allergies()),
            None,
            section("Physical examination", ("425044008", "Physical exam section"), b.observations(),
                    c.text.get("findings")),
            section("Investigation advice", ("721963009", "Order document"), orders),
            section("Medications", ("721912009", "Medication summary document"), b.medications()),
            section("Follow up", ("390906007", "Follow-up encounter"), None, text("plan", "follow_up", "notes")),
            section("Document reference", COMPOSITION_TYPES[kind], b.attachment()),
        ]

    if kind == "DischargeSummaryRecord":
        return [
            section("Chief complaints", ("422843007", "Chief complaint section"), b.conditions(),
                    text("chief_complaint")),
            section("Allergies", ("722446000", "Allergy record"), b.allergies()),
            section("Medical history", ("1003642006", "Past medical history section"), None, c.text.get("history")),
            section("Physical examination", ("425044008", "Physical exam section"), b.observations(),
                    c.text.get("findings")),
            section("Investigations", ("721981007", "Diagnostic studies report"), b.reports([])),
            section("Medications", ("1003606003", "Medication history section"), b.medications()),
            section("Care plan", ("734163000", "Care plan"), None,
                    text("hospital_course", "plan", "follow_up", "notes")),
            section("Document reference", COMPOSITION_TYPES[kind], b.attachment()),
        ]

    # --- Wellness record: measurements grouped by ABDM profile ---
    if kind == "WellnessRecord":
        observations = b.observations(wellness=True)

        def group(end: str) -> list[dict]:
            return [o for o in observations if o["meta"]["profile"][0].endswith(end)]

        return [
            section("Vital Signs", None, group("VitalSigns")),
            section("Body Measurement", None, group("BodyMeasurement")),
            section("Other Observations", None, group("/Observation"), c.text.get("notes")),
            section("Document Reference", None, b.attachment()),
        ]

    # --- Other record types: one section ---
    if kind == "PrescriptionRecord":
        entries = b.medications() + b.attachment(binary=True)
    elif kind == "DiagnosticReportRecord":
        entries = b.reports(b.orders()) + b.attachment()
    elif kind == "ImmunizationRecord":
        entries = b.immunizations() + b.attachment()
    else:   # HealthDocumentRecord
        entries = b.attachment()

    notes = None
    if kind in ("DiagnosticReportRecord", "ImmunizationRecord"):
        notes = None
    elif kind == "PrescriptionRecord" or not c.attachment:
        notes = c.text.get("notes")
    return [section(COMPOSITION_TYPES[kind][1], COMPOSITION_TYPES[kind], entries, notes)]


def build_bundle(c: ClinicalContent, p: Patient, h: Hospital, author: Doctor, doctors=(), version: int = 1) -> dict:
    """The complete FHIR document bundle of one record."""
    b = Builder(c, p, h, author, list(doctors))

    sections = []
    for s in build_sections(b):
        if s:
            sections.append(s)

    # A doctor no other resource points to (e.g. a different doctor approved the record) must still be linked from the
    # Composition, or the bundle fails validation ("isn't reachable ... from the Composition"): record them as attester.
    used = repr(b.resources)
    approvers = []
    for d in b.doctors.values():
        if d is not b.author and f"urn:uuid:{d['id']}" not in used:
            approvers.append({"mode": "professional", "time": iso(c.date), "party": ref(d, d["name"][0]["text"])})

    kind = COMPOSITION_TYPES.get(c.record_type)
    if kind:
        doc_type = coded(SNOMED, kind[0], kind[1])
    else:
        doc_type = {"text": "Wellness Record"}

    composition = resource(
        "Composition", uid("composition", c.key), c.record_type, c.title,
        status="final",
        title=c.title,
        identifier={"system": local(h, "document"), "value": uid("composition", c.key)},
        date=iso(c.date),
        type=doc_type,
        subject=b.subject()["subject"],
        encounter=ref(b.encounter) if b.encounter else None,
        author=[ref(b.author, b.author_name)],
        attester=[{"mode": "legal", "time": iso(c.date), "party": ref(b.role, b.author_name)}, *approvers],
        custodian=ref(b.org, h.name),
        section=sections)

    # The bundle: Composition first, then everyone involved, then the clinical resources
    now = iso(datetime.now(timezone.utc))
    all_resources = [composition, b.patient, *b.doctors.values(), b.role, b.org, *b.resources]
    entries = []
    for r in all_resources:
        entries.append({"fullUrl": f"urn:uuid:{r['id']}", "resource": r})

    return {
        "resourceType": "Bundle",
        "id": uid("bundle", c.key),
        "meta": {"versionId": str(version), "lastUpdated": now, "profile": [NRCES + "DocumentBundle"]},
        "identifier": {"system": local(h, "bundle"), "value": uid("bundle", c.key)},
        "type": "document",
        "timestamp": now,
        "entry": entries,
    }
