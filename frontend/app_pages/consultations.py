import streamlit as st

from ui import (CONSULTATION, can, fmt_datetime, open_link, paged_table, patient_label, patient_picker, start_consultation,
                status_label, user)

is_doctor = user()["role_code"] == "doctor"


@st.dialog("New consultation")
def new_consultation() -> None:
    patient = patient_picker("newcons")
    if st.button("Start consultation", type="primary", disabled=patient is None):
        start_consultation(patient["id"])


with st.container(horizontal=True, vertical_alignment="bottom"):
    status = st.segmented_control("Status", ["All", "Draft", "Finalized", "Cancelled"], default="All", key="cons_status")
    mine = st.toggle("My patients", value=is_doctor, key="cons_mine") if is_doctor else False
    if can("consultation:write") and user().get("doctor_id") and st.button("New consultation", type="primary",
                                                                           icon=":material/add:"):
        new_consultation()

items = paged_table(
    "/consultations", "cons_page", alt="Consultations", caption="{total} consultation(s)", mine=mine or None,
    status={"Draft": "draft", "Finalized": "approved", "Cancelled": "cancelled"}.get(status or "All"),
    row=lambda e: {"#": e["id"], "Visit": fmt_datetime(e["visit_at"]), "Patient": patient_label(e["patient"]),
                   "Doctor": e["doctor"]["full_name"], "Chief complaint": e["chief_complaint"] or "",
                   "Diagnosis": ", ".join(c["display"] for c in e["conditions"]),
                   "Status": status_label(e["status"], "Finalized")})
open_link("Open consultation", items, "cons_open",
          lambda e: f"#{e['id']} · {e['patient']['full_name']} · {fmt_datetime(e['visit_at'])}", CONSULTATION)
