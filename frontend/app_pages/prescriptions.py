from ui import PRESCRIPTION, fmt_date, open_link, paged_table, patient_label, status_filter, status_label

STATUSES = ["draft", "pending_approval", "approved", "rejected", "cancelled"]
status = status_filter("Status", STATUSES, "rx_status")
items = paged_table(
    "/prescriptions", "rx_page", alt="Prescriptions", caption="{total} prescription(s)", status=status,
    row=lambda p: {"#": p["id"], "Date": fmt_date(p["prescription_date"]), "Patient": patient_label(p["patient"]),
                   "Doctor": p["doctor"]["full_name"], "Medicines": ", ".join(i["medicine_name"] for i in p["items"]),
                   "Status": status_label(p["status"])})
open_link("Open prescription", items, "rx_open",
          lambda p: f"#{p['id']} · {p['patient']['full_name']} · {fmt_date(p['prescription_date'])}", PRESCRIPTION)
