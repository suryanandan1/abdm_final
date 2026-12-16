"""Turn OCR text into clinical fields with simple rules.

The text is read line by line, top to bottom. Every value is stored as {"value", "confidence", "evidence"}:
  confidence - how sure the rule is; below 0.8 the review page asks staff to check the value
  evidence   - the line of the document the value was read from
"""
import re

# How sure we are of a value
SURE = 0.9     # read after a clear label, e.g. "Age: 52"
LIKELY = 0.82  # read from the layout, e.g. a row of a table
GUESS = 0.6    # a guess (staff must check it)

# "Label: value" pairs. The key says where the value goes. Longer labels come before shorter ones.
LABELS = {
    "patient_id": r"patient\s*id|uhid|mrn",
    "age_sex": r"age\s*/\s*(?:sex|gender)",
    "name": r"patient'?s?\s*name|patient|name",
    "age": r"age",
    "gender": r"sex|gender",
    "dob": r"d\.?o\.?b\.?|date\s*of\s*birth",
    "mobile": r"mobile|mob\.?|contact\s*no\.?",
    "abha": r"abha(?:\s*(?:no\.?|number|address|id))?",
    "admitted": r"admitted(?:\s*on)?|admission\s*date|date\s*of\s*admission",
    "discharged": r"discharged(?:\s*on)?|discharge\s*date|date\s*of\s*discharge",
    "report_date": r"reported(?:\s*on)?|collected(?:\s*on)?",
    "date": r"visit\s*date|date",
    "complaint": r"(?:chief\s*|presenting\s*)?complaints?|c/o",
    "history": r"history(?:\s*of\s*present\s*illness)?|h/o",
    "findings": r"(?:on\s*)?examination|o/e|(?:clinical\s*)?findings",
    "diagnosis": r"(?:final\s*|provisional\s*)?diagnos[ie]s|dx",
    "allergy": r"(?:known\s*)?(?:drug\s*)?allerg(?:y|ies)",
    "investigations": r"investigations?|tests?\s*advised",
    "advice": r"advice(?:\s*(?:and|&)\s*follow[\s-]*up)?|instructions?",
    "follow_up": r"follow[\s-]*up|review|next\s*visit",
    "course": r"course\s*in\s*(?:the\s*)?hospital|hospital\s*course",
    "condition": r"condition\s*(?:at|on)\s*discharge",
    "conclusion": r"impression|conclusion|remarks?|interpretation",
    "doctor": r"consultant|ref(?:erred)?\.?\s*by|doctor'?s?(?:\s*name)?",
    "skip": r"ip\s*no\.?|ward|bed|signature|hfr\s*id|phone|ph|tel|e-?mail|time|vitals?",
}
# One big pattern with a named group per label: (?P<patient_id>...)|(?P<age_sex>...)|... followed by ":"
_label_groups = []
for _key, _pattern in LABELS.items():
    _label_groups.append(f"(?P<{_key}>{_pattern})")
LABEL_RE = re.compile(r"(?<![A-Za-z])(?:" + "|".join(_label_groups) + r")\s*[:：]\s*", re.I)
# Labels that can also stand alone on a line as a heading; the lines below them belong to that section
SECTIONS = ["diagnosis", "complaint", "history", "findings", "course", "condition", "advice", "follow_up",
            "conclusion", "investigations"]
TEXT_FIELDS = {"complaint": "encounter.chief_complaint", "history": "encounter.history_of_present_illness",
               "findings": "encounter.examination_findings", "course": "encounter.hospital_course",
               "investigations": "encounter.treatment_plan", "advice": "encounter.instructions",
               "follow_up": "encounter.follow_up", "conclusion": "report_conclusion", "condition": "notes"}
ID_FIELDS = {"patient_id": "hospital_patient_id", "mobile": "mobile", "abha": "abha_number"}
FOLLOW_RE = re.compile(r"(?:review|repeat|follow)\b", re.I)

AGE_RE = re.compile(r"(\d{1,3})\s*(years?|yrs?|y|months?|mos?|days?|d)\b\.?\s*[/,]?\s*(male|female|m|f|o)?\b", re.I)
GENDERS = {"m": "M", "male": "M", "f": "F", "female": "F", "o": "O"}
DATE_RE = re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4}|\d{2})\b")

QUALIFICATIONS = r"MBBS|BAMS|BHMS|BDS|MDS|MD|MS|DM|MCh|DNB|DCH|DGO|DA|DOMS|DLO|FRCS|MRCP|FCPS|PhD|MPH"
QUAL_RE = re.compile(rf"\b(?:{QUALIFICATIONS})\b")
REG_RE = re.compile(r"\breg(?:istration)?\.?\s*(?:no\.?|number)?\s*[:.]?\s*([A-Z]{2,}[A-Z0-9/-]*\d[A-Z0-9/-]*)", re.I)
ICD_RE = re.compile(r"\(\s*([A-Z1l|]\d{2}(?:\.\w{1,4})?)\s*\)")

# Medicines: "1. Tab Paracetamol 650 mg 1-0-1 after food x 5 days"
RX_RE = re.compile(r"(?:rx|r/x|℞|r)[.:]?(?:\s+(.+))?", re.I)  # the "Rx" sign, sometimes with the first medicine after it
MEDS_HEADING_RE = re.compile(r"(?:medicines?|medications?|treatment)\b[^:\d]*:?", re.I)
FORMS = r"tab(?:let)?s?|cap(?:sule)?s?|syp|syrup|susp(?:ension)?|inj(?:ection)?|drops?|oint(?:ment)?|cream|gel|lotion|" \
        r"inhaler|sachets?|ors|spray"
MED_LINE_RE = re.compile(rf"(?:\d{{1,2}}\s*[.)]?\s*)?(?:{FORMS})\b", re.I)
STRENGTH_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:mg|mcg|g|gm|ml|iu|units?|%)(?![A-Za-z])(?:\s*/\s*\d*\s*ml)?", re.I)
DOSE_RE = re.compile(r"\b(\d+(?:\.\d+)?\s*(?:tabs?|tablets?|caps?|capsules?|ml|drops?|sachets?|nebs?|puffs?|units?|tsp))\b", re.I)
DURATION_RE = re.compile(r"\b(\d{1,3})\s*(days?|d|weeks?|wks?|months?)\b", re.I)
DURATION_UNITS = {"d": "days", "w": "weeks", "m": "months"}
INSTRUCTION_RE = re.compile(r"\b(?:after|before|with|empty)\s+(?:food|meals?|stomach|breakfast|lunch|dinner)\b|"
                            r"\beach\s+nostril\b|\bin\s+\d+\s*\w*\s*(?:of\s*)?water\b|\bif\s+[^,;()]*[^,;()\s]", re.I)
FREQUENCIES = [  # checked in this order; the first match wins
    ("QID", r"1-1-1-1|qid|four times"), ("TDS", r"1-1-1|tds|tid|thrice|three times"),
    ("BD", r"1-0-1|1-1-0|0-1-1|bd|bid|twice"), ("WEEKLY", r"weekly|per week|once a week"),
    ("OD", r"1-0-0|0-1-0|od|once"), ("HS", r"0-0-1|hs|at bedtime|at night"),
    ("SOS", r"sos|prn|as needed|if needed"), ("Q6H", r"q6h"), ("Q8H", r"q8h"), ("STAT", r"stat"),
]
ROUTES = [("nasal", r"nasal|nostril"), ("inhalation", r"neb\w*|inhal\w*"), ("ophthalmic", r"eye|ophth\w*"),
          ("otic", r"ear"), ("topical", r"oint\w*|cream|gel|lotion"), ("iv", r"i\.?v|intravenous"),
          ("im", r"i\.?m|intramuscular"), ("oral", r"tab\w*|cap\w*|syp|syrup|susp\w*|sachets?|ors")]

# Vital signs: (name, pattern, unit); the first group of the pattern is the reading
VITALS = [
    ("Temperature", r"temp(?:erature)?\s*[:.]?\s*(\d{2,3}(?:\.\d)?)\s*°?\s*([FC])\b", None),
    ("Pulse", r"(?:pulse|pr|hr|heart\s*rate)\s*[:.]?\s*(\d{2,3})", "/min"),
    ("Blood pressure", r"(?:bp|blood\s*pressure)\s*[:.]?\s*(\d{2,3}\s*/\s*\d{2,3})", "mmHg"),
    ("SpO2", r"spo\s*2\s*[:.]?\s*(\d{2,3})", "%"),
    ("Respiratory rate", r"(?:rr|resp(?:iratory)?\s*rate)\s*[:.]?\s*(\d{1,2})", "/min"),
    ("Weight", r"(?:wt|weight)\s*[:.]?\s*(\d{1,3}(?:\.\d)?)", "kg"),
    ("Height", r"(?:ht|height)\s*[:.]?\s*(\d{2,3}(?:\.\d)?)", "cm"),
]
VITAL_WORDS = r"temp(?:erature)?|pulse|pr|hr|bp|spo2?|rr|wt|weight|ht|height"

# Lab results: "Haemoglobin 13.5 g/dL 13-17" or "TSH: 8.9 mIU/L"
UNITS = r"%|g/dl|gm/dl|gm%|mg/dl|mmol/l|[uµ]mol/l|m?iu/m?l|[uµ]iu/ml|u/l|ng/ml|pg/ml|meq/l|fl|pg|sec|" \
        r"(?:cells|lakhs?|mill(?:ion)?s?|thou)?/(?:cumm|[uµ]l|mm3)"
RESULT_WORDS = r"negative|positive|non[\s-]*reactive|reactive|nil|absent|present|trace|normal"
LAB_ROW_RE = re.compile(rf"(?P<name>[A-Za-z][\w ()./,'+-]*?)\s+(?P<value>\d+(?:\.\d+)?|{RESULT_WORDS})\s*(?P<flag>H|L|High|Low)?"
                        rf"\s+(?P<unit>{UNITS})?\s*(?P<range>[<>]?\s*\d+(?:\.\d+)?(?:\s*(?:-|–|to)\s*\d+(?:\.\d+)?)?)?", re.I)
LAB_INLINE_RE = re.compile(rf"\b([A-Z][A-Za-z0-9]{{1,12}})\s*:\s*(\d+(?:\.\d+)?)\s*({UNITS})(?![A-Za-z])", re.I)
PANEL_RE = re.compile(r"[A-Z][A-Z0-9 /()&,-]{4,}")  # an upper-case title such as "LIPID PROFILE"
PANEL_WORDS_RE = re.compile(r"test|profile|count|panel|function|haematology|hematology|biochemistry|serology|urine|"
                            r"lipid|thyroid|analysis|culture|hormone|electrolytes", re.I)

# Lines to ignore: test-document stamps, page numbers, a signature such as "S. Banerjee"
NOISE_RE = re.compile(r"(?i:sample\s*document|fictional|^page\s*\d+(?:\s*of\s*\d+)?$|end\s*of\s*report)|^[A-Z]\.\s*[A-Z][a-z]+$")

EMPTY = {"value": None, "confidence": 0, "evidence": None}


def field(value, confidence=SURE, evidence=None) -> dict:
    """A value, how sure we are of it, and the document line it came from (shortened to 20 words)."""
    value = " ".join(str(value or "").split()).strip(" ,;:-")   # tidy spaces and stray punctuation
    if not value:
        return EMPTY
    words = (evidence or "").split()
    short_evidence = " ".join(words[:20])
    if len(words) > 20:
        short_evidence += " …"
    return {"value": value, "confidence": confidence, "evidence": short_evidence}


def iso_date(text: str) -> str | None:
    """'20/11/2026' -> '2026-11-20'. Indian documents write day/month/year."""
    m = DATE_RE.search(text)
    if not m or not (1 <= int(m[1]) <= 31 and 1 <= int(m[2]) <= 12):
        return None
    year = int(m[3])
    if len(m[3]) == 2:   # "26" -> 2026
        year += 2000
    return f"{year}-{int(m[2]):02d}-{int(m[1]):02d}"


def clean_lines(text: str) -> list[tuple[str, list[str]]]:
    """Split OCR text into (line, cells). Table cells are separated by tabs or "|" (OCR engine 3 writes markdown)."""
    lines = []
    for raw in text.replace("\r", "").split("\n"):
        raw = re.sub(r"^\s*(?:#+|[-*•])\s+|\*\*", "", raw)  # markdown headings, bullets and **bold**
        cells = [c.strip() for c in re.split(r"[\t|]", raw)]
        cells = [c for c in cells if c and not re.fullmatch(r":?-{2,}:?", c)]  # drop "|---|" table borders
        line = " ".join(cells)
        if line and not NOISE_RE.search(line):
            lines.append((line, cells))
    return lines


def add_text(record: dict, path: str, text: str, line: str, confidence=SURE):
    """Add text to a field such as "encounter.follow_up"; a section often runs over several lines."""
    group, _, name = path.rpartition(".")
    target = record[group] if group else record
    old = target[name]
    if old["value"]:
        new_text = f"{old['value']} {text}"
    else:
        new_text = text
    target[name] = field(new_text, confidence, old["evidence"] or line)


def split_labels(line: str) -> list[tuple[str | None, str]]:
    """'Name: Priya Das  Age: 8 yrs' -> [(None, ''), ('name', 'Priya Das'), ('age', '8 yrs')]"""
    parts = []
    key = None   # the label of the text being read (None before the first label)
    start = 0    # where that text starts
    for m in LABEL_RE.finditer(line):
        parts.append((key, line[start:m.start()].strip()))
        key = m.lastgroup   # the name of the group that matched, e.g. "age"
        start = m.end()
    parts.append((key, line[start:].strip()))
    return parts


def age_and_gender(text: str):
    """'Arjun Mehta 52 Y /M' -> ('52 years', 'M', 'Arjun Mehta')"""
    m = AGE_RE.search(text)
    if not m:
        return None, None, text
    unit = {"y": "years", "m": "months", "d": "days"}[m[2][0].lower()]
    return f"{m[1]} {unit}", GENDERS.get((m[3] or "").lower()), text[:m.start()]


def read_labels(parts: list, line: str, record: dict, section: str | None) -> str | None:
    """Store every "label: value" of a line. Returns the section the line leaves us in."""
    patient = record["patient"]
    encounter = record["encounter"]
    for key, val in parts:
        if key is None:
            continue  # text before the first label
        if key in TEXT_FIELDS or key == "diagnosis":
            section = key   # the next lines may continue this section
        else:
            section = None
        if not val or key == "skip":
            continue
        if key in ("name", "age", "age_sex", "gender"):
            age, gender, rest = age_and_gender(val)
            if key == "name":
                patient["name"] = field(rest, LIKELY if age else SURE, line)
            if key == "age" and not age and val.split()[0].isdigit():
                age = val.split()[0] + " years"  # just a number in an "Age" box
            if key == "gender" and not gender:
                gender = GENDERS.get(val.split()[0].lower())
            if age:
                patient["age"] = field(age, SURE, line)
            if gender:
                patient["gender"] = field(gender, SURE, line)
        elif key in ID_FIELDS:
            patient[ID_FIELDS[key]] = field(val.split()[0], SURE, line)
        elif key == "dob":
            patient["date_of_birth"] = field(iso_date(val) or val, SURE, line)
        elif key == "admitted":
            encounter["admission_date"] = field(iso_date(val) or val, LIKELY, line)
        elif key == "discharged":
            discharge = field(iso_date(val) or val, LIKELY, line)
            encounter["discharge_date"] = discharge
            record["document_date"] = discharge
        elif key in ("date", "report_date") and iso_date(val):
            record["document_date"] = field(iso_date(val), LIKELY, line)
            if key == "date":
                encounter["visit_date"] = field(iso_date(val), LIKELY, line)
        elif key == "doctor":
            if not val.lower().startswith("dr"):
                val = "Dr. " + val
            read_doctor(val, record)
        elif key == "diagnosis":
            add_diagnoses(val, line, record)
        elif key == "allergy":
            for allergy in re.split(r"[;,]", val):
                if allergy.strip() and not re.match(r"\s*(?:nil|none|nkda|no known)", allergy, re.I):
                    record["allergies"].append({"substance": field(allergy, SURE, line), "reaction": EMPTY})
        elif key in TEXT_FIELDS:
            add_text(record, TEXT_FIELDS[key], val, line)
    return section


def is_doctor_line(line: str) -> bool:
    """'Dr. Ananya Rao, MD', 'Reg. No.: KMC-123' or '(MBBS, MD)' under a signature."""
    return bool(re.match(r"(?:dr|reg(?:istration)?)[.\s]", line, re.I) or QUAL_RE.match(line.lstrip("( ")))


def read_doctor(line: str, record: dict):
    """Doctor name, qualification, specialization and registration number. The first doctor on the page wins."""
    doctor = record["doctor"]

    def put(key, value, confidence=SURE):
        if value and not doctor[key]["value"]:
            doctor[key] = field(value, confidence, line)

    name = re.search(r"\b[Dd][Rr]\.?\s*([A-Z][\w.]*(?:\s+[A-Z][\w.]*){0,3})", line)
    if name:
        put("name", "Dr. " + re.split(rf"\s+(?:{QUALIFICATIONS})\b", name[1])[0])
    qualifications = list(dict.fromkeys(QUAL_RE.findall(line)))   # without repeats, in order
    put("qualification", ", ".join(qualifications))
    speciality = re.search(r"\(([A-Za-z][A-Za-z &-]+)\)", line)  # "(General Medicine)"
    if speciality and not QUAL_RE.fullmatch(speciality[1]):
        put("specialization", speciality[1], LIKELY)
    reg = REG_RE.search(line)
    if reg:
        put("registration_number", reg[1])


def add_diagnoses(text: str, line: str, record: dict):
    """'Hypothyroidism (E03.9); Type 2 diabetes (E11.9)' -> two diagnoses with their ICD-10 codes."""
    for part in re.split(r";|(?<=\))\s*,", text):
        part = re.sub(r"^\s*\d{1,2}\s*[.)]\s*", "", part)  # drop "1." numbering
        code = None
        confidence = SURE
        m = ICD_RE.search(part)
        if m:
            code = m[1]
            part = part[:m.start()] + part[m.end():]   # the text without "(E03.9)"
            if code[0] in "1l|":  # OCR often reads the letter I as 1: "(110)" is I10
                code = "I" + code[1:]
                confidence = GUESS
        if len(part.strip(" ,.;-")) >= 3:
            record["diagnoses"].append({"text": field(part, SURE, line), "icd10_code": field(code, confidence, line)})


def add_vitals(line: str, record: dict) -> bool:
    """Readings such as 'BP 120/80', 'SpO2 96%', 'Wt: 24kg'. Returns True if the line has any."""
    seen = set()   # vitals we already have (the first reading wins)
    for v in record["vitals"]:
        seen.add(v["name"]["value"])

    found = False
    for name, pattern, unit in VITALS:
        m = re.search(rf"\b{pattern}", line, re.I)
        if m:
            found = True
            if name not in seen:
                if not unit:
                    unit = "°" + m[2].upper()  # temperature: °F or °C
                reading = m[1].replace(" ", "")   # "120 / 80" -> "120/80"
                record["vitals"].append({"name": field(name, SURE, line), "value": field(reading, SURE, line),
                                         "unit": field(unit, SURE, line)})
    return found


def lab_result(line, name, value, unit=None, ref_range=None, flag=None, panel=None) -> dict:
    """One lab result. The flag is shortened to one letter: "High" -> "H"."""
    return {"test_name": field(name, LIKELY, line), "value": field(value, LIKELY, line), "unit": field(unit, LIKELY, line),
            "reference_range": field(ref_range, LIKELY, line), "flag": field((flag or "")[:1].upper(), LIKELY, line),
            "panel_name": field(panel, LIKELY, line)}


def add_inline_labs(line: str, record: dict) -> bool:
    """'TSH: 8.9 mIU/L  HbA1c: 7.9 %' -> two lab results. Returns True if the line has any."""
    found = False
    for name, value, unit in LAB_INLINE_RE.findall(line):
        if re.fullmatch(VITAL_WORDS, name, re.I):
            continue   # "Pulse: 80 /min" is a vital sign, not a lab result
        record["lab_results"].append(lab_result(line, name, value, unit))
        found = True
    return found


def frequency(text: str) -> str | None:
    """'1-0-1', 'twice daily', 'BD' -> 'BD'"""
    text = re.sub(r"\s*-\s*", "-", text.lower())  # "1 - 0 - 1" -> "1-0-1"
    for code, words in FREQUENCIES:
        if re.search(rf"\b(?:{words})\b", text):
            return code
    return None


def route(text: str) -> str | None:
    """'Tab ...' -> 'oral', 'Saline nasal drops' -> 'nasal'"""
    for name, words in ROUTES:
        if re.search(rf"\b(?:{words})\b", text, re.I):
            return name
    return None


def starts_medicine(line: str, cells: list[str]) -> bool:
    """'1. Tab X', '3) Saline drops', a numbered table row, 'Tab X' or 'Budesonide 0.5 mg' start a new medicine.
    A line that starts with a number ('5 ml TDS x 5 days') belongs to the medicine above it."""
    if re.match(r"\d{1,2}\s*[.)]\s*[A-Za-z]", line) or (len(cells) >= 3 and cells[0].isdigit()):
        return True
    return not line[0].isdigit() and bool(MED_LINE_RE.match(line) or STRENGTH_RE.search(line))


def read_medicine(line: str, cells: list[str]) -> dict:
    """'1. Tab Levothyroxine 50 mcg 1-0-0 empty stomach x 90 days' -> a medication."""
    text = re.sub(r"^\d{1,2}\s*[.)]?\s*(?=[A-Za-z])", "", line)  # drop the row number
    strength = STRENGTH_RE.search(text)
    if strength:
        name = text[:strength.end()]           # the name ends after the strength: "Tab Levothyroxine 50 mcg"
    else:
        name = re.split(r"\s+\d", text)[0]    # or before the first number
    med = {"name": field(name, LIKELY, line), "dosage": EMPTY, "route": field(route(text), LIKELY, line),
           "frequency": EMPTY, "duration": EMPTY, "quantity": EMPTY, "instructions": EMPTY}
    add_medicine_details(med, text[len(name):], line)
    if len(cells) >= 3 and cells[-1].isdigit() and not med["duration"]["value"]:
        med["duration"] = field(f"{cells[-1]} days", LIKELY, line)  # the "Days" column of a medicine table
    return med


def add_medicine_details(med: dict, text: str, line: str):
    """Fill the empty dose, frequency, duration, route and instructions of a medicine from text like '5 ml TDS x 5 days'."""
    if re.fullmatch(r"\s*\d{1,3}\s*", text):  # a lone number under a table row: probably the days
        if not med["duration"]["value"]:
            med["duration"] = field(f"{text.strip()} days", GUESS, line)
        return
    dose = DOSE_RE.search(text)
    duration = DURATION_RE.search(text)
    found = {
        "dosage": dose[1] if dose else None,
        "frequency": frequency(text),
        "route": route(text),
        "duration": f"{duration[1]} {DURATION_UNITS[duration[2][0].lower()]}" if duration else None,   # "5 days"
    }
    for key, value in found.items():
        if value and not med[key]["value"]:   # do not overwrite what we already have
            med[key] = field(value, LIKELY, line)

    extra = INSTRUCTION_RE.findall(text)   # e.g. ["after food"]
    if extra:
        instructions = []
        if med["instructions"]["value"]:
            instructions.append(med["instructions"]["value"])
        instructions += extra
        med["instructions"] = field(", ".join(instructions), LIKELY, line)


def section_heading(line: str) -> str | None:
    """'Diagnosis:' or 'ADVICE' alone on a line -> the section it starts ("diagnosis", "advice", ...)."""
    for key in SECTIONS:
        if re.fullmatch(rf"(?:{LABELS[key]})\s*[:.]?", line, re.I):
            return key
    return None


def parse(text: str) -> dict:
    """OCR text -> dict shaped like extraction.Extraction[AIField]."""
    # An empty record; dict.fromkeys(["a", "b"], EMPTY) gives {"a": EMPTY, "b": EMPTY}
    record = {
        "document_type": "other", "document_date": EMPTY, "report_conclusion": EMPTY, "notes": EMPTY,
        "patient": dict.fromkeys(["name", "age", "gender", "date_of_birth", "mobile", "abha_number",
                                  "hospital_patient_id"], EMPTY),
        "doctor": dict.fromkeys(["name", "registration_number", "qualification", "specialization", "facility_name"], EMPTY),
        "encounter": dict.fromkeys(["visit_date", "admission_date", "discharge_date", "chief_complaint",
                                    "history_of_present_illness", "examination_findings", "hospital_course",
                                    "treatment_plan", "follow_up", "instructions"], EMPTY),
        "diagnoses": [], "allergies": [], "vitals": [], "medications": [], "lab_results": [], "immunizations": [],
    }
    section = None  # the part of the document we are in: "meds", "diagnosis", "advice", "lab", ...
    med = None  # the medicine being read: its dose and timing are often on the next line
    panel = None  # the lab panel title above lab rows, e.g. "LIPID PROFILE"

    for n, (line, cells) in enumerate(clean_lines(text)):
        # 1. Headings and lines that are about one thing
        if n == 0 and not is_doctor_line(line) and not LABEL_RE.search(line):
            record["doctor"]["facility_name"] = field(re.split(r"\s+-\s+", line)[0], LIKELY, line)  # letterhead
            continue
        if re.search(r"discharge\s*summary", line, re.I):
            record["document_type"] = "discharge_summary"
            continue
        rx = RX_RE.fullmatch(line)
        if rx or MEDS_HEADING_RE.fullmatch(line):
            section = "meds"
            med = None
            if not (rx and rx[1]):
                continue
            # "R 1. ORS sachets": the first medicine is on the Rx line
            line = rx[1]
            cells = [rx[1]]
        heading = section_heading(line)
        if heading:
            section = heading
            med = None
            continue
        if PANEL_RE.fullmatch(line) and PANEL_WORDS_RE.search(line):
            section = "lab"
            panel = line
            continue
        if is_doctor_line(line):
            read_doctor(line, record)
            section = None
            med = None
            continue

        # 2. Vitals, "TSH: 8.9 mIU/L" and "Label: value" pairs anywhere in the line
        has_vitals = add_vitals(line, record)
        has_labs = add_inline_labs(line, record)
        has_readings = has_vitals or has_labs
        parts = split_labels(line)
        if len(parts) > 1:
            section = read_labels(parts, line, record, section)
            med = None
            continue
        if has_readings and section != "condition":
            continue
        complaint = re.match(r"c/o\s+(.+)", line, re.I)   # "c/o fever and cough"
        if complaint:
            add_text(record, TEXT_FIELDS["complaint"], complaint[1], line)
            continue

        # 3. Medicines
        if section is None and MED_LINE_RE.match(line):
            section = "meds"  # a medicine with no "Rx" above it
        if section == "meds":
            if starts_medicine(line, cells):
                med = read_medicine(line, cells)
                record["medications"].append(med)
                continue
            if med and (line[0].isdigit() or not med["frequency"]["value"]):
                add_medicine_details(med, line, line)
                continue
            if len(line.split()) <= 2:
                continue  # what is left of a table header, e.g. "Days"
            section = "advice"  # free text after the medicines, e.g. "Steam inhalation twice daily"

        # 4. Lab rows, diagnoses and the text of the current section
        row = LAB_ROW_RE.fullmatch(line)
        if row and (row["unit"] or row["range"]):
            record["lab_results"].append(lab_result(line, row["name"], row["value"], row["unit"], row["range"],
                                                    row["flag"], panel))
            section = "lab"
        elif section == "diagnosis":
            add_diagnoses(line, line, record)
        elif FOLLOW_RE.match(line) and section in (None, "advice", "lab"):
            add_text(record, "encounter.follow_up", line, line, LIKELY)
        elif section in TEXT_FIELDS:
            add_text(record, TEXT_FIELDS[section], line, line, LIKELY)

    # Document type, when no title said it
    if record["document_type"] == "other":
        if len(record["lab_results"]) >= 2 and not record["medications"]:
            record["document_type"] = "lab_report"
        elif record["medications"]:
            record["document_type"] = "prescription"
        elif record["diagnoses"] or record["encounter"]["chief_complaint"]["value"]:
            record["document_type"] = "opd_consultation"
        elif any(f["value"] for f in record["encounter"].values()):
            record["document_type"] = "clinical_note"
    return record
