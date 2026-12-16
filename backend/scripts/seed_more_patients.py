"""Add the 100 generated demo patients (app/demo.py GENERATED) with visits that other hospitals can fetch via ABDM HIU.

  * 75 one-time patients: registered at their home hospital, one visit there.
  * 25 frequent patients: registered at their home hospital and one other, 7-9 visits for different purposes
    spread over the last two years (most at home, the rest at the other hospital).
Every visit: a finalised consultation, an approved prescription 
recorded through the API as the hospital's own staff, turned into FHIR documents, checked with the HL7 validator
(in batches: one validator run checks many documents), then the patient's ABHA is verified and the records linked.
Every patient (old and new) gets a portal sign-in: username = ABHA address, password PORTAL_PASSWORD.

Safe to run again: existing registrations and visits are skipped.
    python scripts\\seed_more_patients.py [--skip-validation] [--batch 40] [--workers 2]
"""
import argparse
import json
import random
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app import demo, fhir
from app.config import settings
from app.database import SessionLocal
from app.main import app
from app.models import (Condition, Encounter, FhirRecord, Hospital, Patient, Prescription, User,
                        utcnow)
from app.routers.fhir import describe, issue, validator_available
from app.routers.portal import create_patient_account
from app.security import create_session, hash_password
from app.services import audit

PORTAL_PASSWORD = "Surya@2003"
STAFF = {  # username of each role at each demo hospital
    "CGH": {"reception": "reception", "doctors": ["dr.mehta", "dr.rao"], "hims": "hims"},
    "GVH": {"reception": "gvh.reception", "doctors": ["gvh.shetty", "gvh.kulkarni"], "hims": "gvh.hims"},
    "RMC": {"reception": "rmc.reception", "doctors": ["rmc.malhotra", "rmc.sheikh"], "hims": "rmc.hims"},
}


def med(name, dose, freq, days, qty, instructions, route="oral"):
    return {"medicine_name": name, "dosage": dose, "route": route, "frequency": freq, "duration_days": days,
            "quantity": qty, "instructions": instructions}


def dx(display, code, status="confirmed"):
    return {"display": display, "code": code, "verification_status": status}


# Purposes of a visit: complaint, vitals, diagnosis, plan, medicines
PURPOSES = [
    ("Fever and body ache for three days", {"temperature": 38.6, "pulse": 98}, dx("Viral infection, unspecified", "B34.9", "provisional"),
     "Rest, fluids, paracetamol as needed", [med("Paracetamol 650 mg tablet", "1 tablet", "TDS", 5, 15, "After food")]),
    ("Follow-up of type 2 diabetes", {"pulse": 78, "systolic_bp": 130, "diastolic_bp": 84}, dx("Type 2 diabetes mellitus", "E11.9"),
     "Continue metformin; diet and walking", [med("Metformin 500 mg tablet", "1 tablet", "BD", 90, 180, "After meals")]),
    ("High blood pressure on home monitoring", {"pulse": 84, "systolic_bp": 154, "diastolic_bp": 96}, dx("Essential (primary) hypertension", "I10"),
     "Start amlodipine; low-salt diet; home BP log", [med("Amlodipine 5 mg tablet", "1 tablet", "OD", 30, 30, "In the morning")]),
    ("Wheezing and breathlessness at night", {"pulse": 92, "respiratory_rate": 22, "spo2": 95}, dx("Asthma, unspecified", "J45.909"),
     "Inhaler technique explained; avoid triggers", [med("Salbutamol 100 mcg inhaler", "2 puffs", "SOS", 30, 1, "When breathless", "inhalation")],
     None),
    ("Burning urination for two days", {"temperature": 37.9, "pulse": 88}, dx("Urinary tract infection, site not specified", "N39.0", "provisional"),
     "Plenty of water; complete the antibiotic course", [med("Nitrofurantoin 100 mg capsule", "1 capsule", "BD", 5, 10, "After food")]),
    ("Tiredness and weight gain", {"pulse": 64, "systolic_bp": 124, "diastolic_bp": 80}, dx("Hypothyroidism, unspecified", "E03.9"),
     "Start levothyroxine; recheck in 6 weeks", [med("Levothyroxine 50 mcg tablet", "1 tablet", "OD", 42, 42, "Empty stomach")]),
    ("Lower back pain after lifting", {"pulse": 80, "systolic_bp": 126, "diastolic_bp": 82}, dx("Low back pain", "M54.5"),
     "Back exercises; avoid heavy lifting", [med("Diclofenac 50 mg tablet", "1 tablet", "BD", 5, 10, "After food")]),
    ("Acidity and upper abdominal burning", {"pulse": 76, "systolic_bp": 120, "diastolic_bp": 78}, dx("Gastritis, unspecified", "K29.7"),
     "Small frequent meals; avoid spicy food", [med("Pantoprazole 40 mg tablet", "1 tablet", "OD", 14, 14, "Before breakfast")]),
    ("Itchy red rash on both arms", {"temperature": 36.9, "pulse": 74}, dx("Dermatitis, unspecified", "L30.9", "provisional"),
     "Avoid new soaps; moisturise", [med("Cetirizine 10 mg tablet", "1 tablet", "HS", 7, 7, "At night")]),
    ("Cut on left hand from a kitchen knife", {"pulse": 86, "systolic_bp": 122, "diastolic_bp": 80}, dx("Open wound of hand", "S61.9"),
     "Wound cleaned and dressed; dressing every two days", [med("Amoxicillin 500 mg capsule", "1 capsule", "TDS", 5, 15, "After food")]),
    ("Cough with yellow sputum for a week", {"temperature": 38.1, "pulse": 94, "respiratory_rate": 20, "spo2": 96},
     dx("Acute bronchitis, unspecified", "J20.9", "provisional"), "Steam inhalation; antibiotic course",
     [med("Azithromycin 500 mg tablet", "1 tablet", "OD", 3, 3, "One hour before food")]),
    ("Dizziness and fatigue", {"pulse": 102, "systolic_bp": 108, "diastolic_bp": 70}, dx("Iron deficiency anaemia, unspecified", "D50.9"),
     "Iron-rich diet; iron supplement for three months", [med("Ferrous sulphate 200 mg tablet", "1 tablet", "OD", 90, 90, "After lunch")]),
    ("Headache on one side with nausea", {"pulse": 82, "systolic_bp": 128, "diastolic_bp": 84}, dx("Migraine, unspecified", "G43.9"),
     "Regular sleep; headache diary", [med("Naproxen 250 mg tablet", "1 tablet", "SOS", 10, 10, "At onset of headache")]),
    ("Knee pain while climbing stairs", {"pulse": 78, "systolic_bp": 136, "diastolic_bp": 86}, dx("Primary osteoarthritis of knee", "M17.1"),
     "Quadriceps exercises; weight reduction", [med("Paracetamol 500 mg tablet", "1 tablet", "BD", 10, 20, "After food")]),
    ("Routine health check-up", {"pulse": 72, "systolic_bp": 118, "diastolic_bp": 76}, dx("General medical examination", "Z00.0"),
     "No active complaints; yearly check-up advised", [med("Vitamin D3 60000 IU capsule", "1 capsule", "WEEKLY", 56, 8, "With milk")]),
]


class Api:
    """Calls the real API in-process as a given staff user (a fresh session for each user, no password needed)."""

    def __init__(self):
        self.client, self.tokens = TestClient(app), {}

    def __call__(self, method: str, path: str, username: str, body=None, ok=(200, 201)):
        if username not in self.tokens:
            with SessionLocal() as db:
                user = db.scalar(select(User).where(User.username == username, User.is_active.is_(True)))
                if user is None:
                    sys.exit(f"Staff account {username} is missing or inactive: run python init_db.py --demo first")
                self.tokens[username] = {"Authorization": f"Bearer {create_session(db, user)}"}
                db.commit()
        r = self.client.request(method, f"/api{path}", headers=self.tokens[username], json=body)
        if r.status_code not in ok:
            raise RuntimeError(f"{method} {path} as {username}: HTTP {r.status_code} {r.text[:300]}")
        return r.json() if r.content else None


def plan_visits(person: dict, index: int) -> list[tuple[str, datetime, tuple]]:
    """(hospital code, visit time, purpose) for one generated person, the same on every run."""
    rng = random.Random(f"visits-{index}")
    codes = list(STAFF)
    home = person["home"]
    today = date.today()

    def when(days_back_max: int) -> datetime:
        day = today - timedelta(days=rng.randint(7, days_back_max))
        return datetime.combine(day, time(rng.randint(9, 16), rng.choice((0, 15, 30, 45))))

    if person["group"] == "one_time":
        return [(home, when(365), rng.choice(PURPOSES))]
    other = codes[(codes.index(home) + 1 + index % 2) % 3]
    count = rng.randint(7, 9)
    purposes = rng.sample(PURPOSES, count)  # a different purpose at every visit
    at_other = rng.randint(2, 3)
    times = sorted(when(730) for _ in range(count))
    places = [home] * (count - at_other) + [other] * at_other
    rng.shuffle(places)
    return list(zip(places, times, purposes))


def register(api: Api, db, hospital: Hospital, code: str, person: dict) -> Patient:
    patient = db.scalar(select(Patient).where(Patient.hospital_id == hospital.id,
                                              Patient.abha_address == person["abha_address"]))
    if patient:
        return patient
    body = {k: person[k] for k in ("full_name", "gender", "mobile", "address_line", "city", "state", "pincode",
                                   "abha_number", "abha_address")}
    body.update(date_of_birth=person["date_of_birth"].isoformat(), confirm_not_duplicate=True)
    created = api("POST", "/patients", STAFF[code]["reception"], body)
    db.expire_all()
    return db.get(Patient, created["id"])


def backdate(db, encounter_id: int, rx_id: int, when: datetime) -> None:
    later = when + timedelta(minutes=40)
    db.execute(update(Encounter).where(Encounter.id == encounter_id).values(
        visit_at=when, created_at=when, approved_at=later, updated_at=later))
    db.execute(update(Condition).where(Condition.encounter_id == encounter_id).values(
        created_at=when, updated_at=later, onset_date=when.date()))
    db.execute(update(Prescription).where(Prescription.id == rx_id).values(
        prescription_date=when.date(), created_at=when, approved_at=later, updated_at=later))
    db.commit()


def record_visit(api: Api, db, code: str, patient: Patient, when: datetime, purpose: tuple, turn: int) -> list | None:
    complaint, vitals, diagnosis, plan, medicines = purpose
    if db.scalar(select(Encounter.id).where(Encounter.patient_id == patient.id, Encounter.chief_complaint == complaint,
                                            Encounter.status == "approved")):
        return None  # already recorded on an earlier run
    doctors, team = STAFF[code]["doctors"], STAFF[code]
    doctor = doctors[turn % 2]
    visit = api("POST", "/consultations", doctor, {"patient_id": patient.id})
    api("PUT", f"/consultations/{visit['id']}", doctor, {
        "visit_at": when.isoformat(), "chief_complaint": complaint, "vitals": vitals, "diagnoses": [diagnosis],
        "treatment_plan": plan, "follow_up_instructions": "Review if symptoms persist or worsen"})
    rx = api("POST", "/prescriptions", doctor, {"encounter_id": visit["id"], "items": medicines})
    api("POST", f"/prescriptions/{rx['id']}/submit", doctor)
    api("POST", f"/prescriptions/{rx['id']}/approve", doctor)
    api("POST", f"/consultations/{visit['id']}/finalize", doctor)
    backdate(db, visit["id"], rx["id"], when)
    sources = [("consultation", visit["id"]), ("prescription", rx["id"])]
    return [api("POST", "/fhir/records", team["hims"], {"source_type": t, "source_id": i})["id"] for t, i in sources]


# ---- HL7 validation in batches: one validator run checks many documents (start-up dominates the run time) ----

def _java() -> str:
    tools = settings.fhir_validator_jar.parent
    return str(settings.java_path or next(iter([*tools.glob("jdk-*/bin/java.exe"), *tools.glob("jdk-*/bin/java")]), "java"))


def validate_batch(record_ids: list[int]) -> dict[int, tuple[str, list[dict], str]]:
    if not record_ids:
        return {}
    with SessionLocal() as db:
        bundles = {r.id: r.bundle for r in db.scalars(select(FhirRecord).where(FhirRecord.id.in_(record_ids)))}
    with tempfile.TemporaryDirectory() as tmp:
        files = {}
        for rid, bundle in bundles.items():
            path = Path(tmp) / f"rec_{rid}.json"
            path.write_text(json.dumps(bundle), encoding="utf-8")
            files[path.name] = rid
        output = Path(tmp) / "outcome.json"
        run = subprocess.run([_java(), "-jar", str(settings.fhir_validator_jar), *[str(Path(tmp) / f) for f in files],
                              "-version", fhir.FHIR_VERSION, "-ig", fhir.IG_PACKAGE, "-tx", settings.fhir_tx_server,
                              "-output", str(output)], capture_output=True, text=True, timeout=3600)
        if not output.exists():
            raise RuntimeError("The validator produced no result: " + run.stdout[-500:])
        outcome = json.loads(output.read_text(encoding="utf-8"))
    version = next((line.strip() for line in run.stdout.splitlines() if "FHIR Validation tool" in line), "HL7 FHIR Validator")
    validator = f"{version} · FHIR {fhir.FHIR_VERSION} · {fhir.IG_PACKAGE} · terminology: {settings.fhir_tx_server}"
    outcomes = [e["resource"] for e in outcome.get("entry", [])] if outcome.get("resourceType") == "Bundle" else [outcome]
    results = {}
    for oo in outcomes:
        name = next((Path(x.get("valueString", "")).name for x in oo.get("extension", []) if "file" in x.get("url", "")), None)
        if name not in files:
            continue
        entries, issues = bundles[files[name]].get("entry", []), []
        for i in oo.get("issue", []):  # same reading of the outcome as app.routers.fhir.validate
            where = (i.get("expression") or i.get("location") or [None])[0]
            n = re.match(r"Bundle\.entry\[(\d+)\]", where or "")
            place = f"{describe(entries[int(n[1])])}: {where}" if n and int(n[1]) < len(entries) else where
            severity = "error" if i["severity"] in ("error", "fatal") else i["severity"]
            issues.append(issue(severity, "hl7", (i.get("details") or {}).get("text") or i.get("diagnostics") or "", place))
        status = "invalid" if any(x["severity"] == "error" for x in issues) else "valid"
        results[files[name]] = (status, issues, validator)
    return results


def validate_pending(hospital_ids: dict[int, str], batch: int, workers: int) -> None:
    with SessionLocal() as db:
        pending = [r.id for r in db.scalars(select(FhirRecord).where(
            FhirRecord.hospital_id.in_(hospital_ids), FhirRecord.validation_status != "valid").order_by(FhirRecord.id))]
    if not pending:
        return
    chunks = [pending[i:i + batch] for i in range(0, len(pending), batch)]
    print(f"Validating {len(pending)} FHIR document(s) with the HL7 validator: {len(chunks)} batch(es), {workers} at a time...")
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for results in pool.map(validate_batch, chunks):
            with SessionLocal() as db:
                for rid, (status, issues, validator) in results.items():
                    record = db.get(FhirRecord, rid)
                    staff = db.scalar(select(User).where(User.username == STAFF[hospital_ids[record.hospital_id]]["hims"]))
                    record.validation_status, record.validation_issues = status, issues
                    record.validator, record.validated_at = validator, utcnow()
                    audit(db, staff, "fhir.validate", "fhir_record", record.id,
                          {"status": status, "errors": sum(i["severity"] == "error" for i in issues),
                           "version": record.version})
                db.commit()
            done += len(results)
            bad = sum(s != "valid" for s, _, _ in results.values())
            print(f"  {done}/{len(pending)} checked" + (f" ({bad} invalid in this batch)" if bad else ""))


def link_records(api: Api, hospital_ids: dict[int, str], addresses: set[str]) -> None:
    print("Verifying ABHA addresses with ABDM (simulated) and linking validated records...")
    with SessionLocal() as db:
        patients = db.scalars(select(Patient).where(Patient.hospital_id.in_(hospital_ids),
                                                    Patient.abha_address.in_(addresses)).order_by(Patient.id)).all()
        jobs = [(p.id, hospital_ids[p.hospital_id], p.full_name) for p in patients]
    linked_total, problems = 0, []
    for patient_id, code, name in jobs:
        hims = STAFF[code]["hims"]
        overview = api("GET", f"/hip/patients/{patient_id}", hims)
        if not (overview["link"] and overview["link"]["status"] == "verified"):
            result = api("POST", f"/hip/patients/{patient_id}/link-token", hims)
            overview = api("GET", f"/hip/patients/{patient_id}", hims)
            if not (overview["link"] and overview["link"]["status"] == "verified"):
                problems.append(f"{code} {name}: {result['message']}")
                continue
        unlinked = [c["id"] for c in overview["care_contexts"] if c["link_status"] != "linked"]
        if unlinked:
            api("POST", f"/hip/patients/{patient_id}/care-contexts/link", hims, {"care_context_ids": unlinked})
            linked_total += len(unlinked)
    print(f"  {len(jobs) - len(problems)} registration(s) verified, {linked_total} record(s) newly linked")
    for p in problems:
        print("  not verified:", p)


def portal_accounts() -> None:
    """Every patient's ABHA address gets a portal sign-in with PORTAL_PASSWORD (existing ones are reset to it)."""
    with SessionLocal() as db:
        addresses = sorted({a.lower() for a in db.scalars(select(Patient.abha_address).where(Patient.abha_address.is_not(None)))})
        names = {p.abha_address.lower(): p.full_name for p in db.scalars(select(Patient).where(Patient.abha_address.is_not(None)))}
        created = reset = 0
        password_hash = hash_password(PORTAL_PASSWORD)
        for address in addresses:
            user = db.scalar(select(User).where(User.username == address))
            if user is None:
                create_patient_account(db, address, names[address], PORTAL_PASSWORD)
                created += 1
            else:
                user.password_hash, user.is_active = password_hash, True
                reset += 1
        db.commit()
    print(f"Patient portal sign-ins: {created} created, {reset} reset; password {PORTAL_PASSWORD} for all {len(addresses)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--batch", type=int, default=40, help="documents per validator run (default 40)")
    parser.add_argument("--workers", type=int, default=2, help="validator runs in parallel (default 2)")
    parser.add_argument("--skip-validation", action="store_true", help="record visits only; validate and link later")
    args = parser.parse_args()
    if not args.skip_validation and not validator_available():
        sys.exit("The HL7 FHIR validator is not installed: run scripts\\setup_validator.ps1 first")
    api = Api()
    with SessionLocal() as db:
        hospitals = {code: db.scalar(select(Hospital).where(Hospital.code == code)) for code in STAFF}
        if any(h is None for h in hospitals.values()):
            sys.exit("The demo hospitals are missing: run python init_db.py --demo first")
        hospital_ids = {h.id: code for code, h in hospitals.items()}

        print(f"Registering {len(demo.GENERATED)} patients and recording their visits...")
        visits = records = 0
        for index, person in enumerate(demo.GENERATED):
            plan = plan_visits(person, index)
            registered = {}
            for turn, (code, when, purpose) in enumerate(plan):
                if code not in registered:
                    registered[code] = register(api, db, hospitals[code], code, person)
                new = record_visit(api, db, code, registered[code], when, purpose, turn)
                if new is not None:
                    visits, records = visits + 1, records + len(new)
            if (index + 1) % 10 == 0:
                print(f"  {index + 1}/{len(demo.GENERATED)} patients done ({visits} new visits, {records} FHIR documents)")
    portal_accounts()
    if args.skip_validation:
        print("Skipped validation and linking (run again without --skip-validation).")
        return
    validate_pending(hospital_ids, max(1, args.batch), max(1, args.workers))
    link_records(api, hospital_ids, {p["abha_address"] for p in demo.GENERATED})
    print("Done.")


if __name__ == "__main__":
    main()
