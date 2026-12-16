from ui import FHIR_RECORD, fmt_datetime, open_link, paged_table, patient_label, status_filter, status_label

VALIDATION = ["not_validated", "valid", "invalid", "error"]
status = status_filter("Validation", VALIDATION, "fhir_status")
items = paged_table(
    "/fhir/records", "fhir_page", alt="FHIR records", caption="{total} record(s)", validation_status=status,
    empty="No FHIR records yet. Approve a document or use “View FHIR” on an approved record.",
    row=lambda r: {"#": r["id"], "Generated": f"{fmt_datetime(r['generated_at'])} · v{r['version']}",
                   "Patient": patient_label(r["patient"]), "Record": r["record_type"], "Title": r["title"],
                   "Source": f"{r['source_type'].replace('_', ' ')} #{r['source_id']}",
                   "Validation": status_label(r["validation_status"]), "HIP eligible": r["hip_eligible"]})
open_link("Open record", items, "fhir_open", lambda r: f"#{r['id']} · {r['record_type']} · {r['patient']['full_name']}",
          FHIR_RECORD)
