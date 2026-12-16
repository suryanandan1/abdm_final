import streamlit as st

import abha_fetch
from ui import GENDERS, PATIENT, age_of, can, fmt_date, go, open_link, paged_table

with st.container(horizontal=True, vertical_alignment="bottom"):
    query = st.text_input("Search", key="patients_q", placeholder="Name, patient ID, mobile or ABHA address")
    verified = st.segmented_control("ABHA", ["All", "Verified", "Not verified"], default="All", key="patients_abha")
    if can("patient:create") and st.button("Register patient", icon=":material/person_add:", type="primary"):
        go("app_pages/patient_register.py")

items = paged_table(
    "/patients", "patients_page", alt="Patients matching the search", caption="{total} patient(s)",
    q=query.strip(), abha_verified={"Verified": True, "Not verified": False}.get(verified or "All"),
    row=lambda p: {"Patient ID": p["patient_code"], "Name": p["full_name"],
                   "Age / gender": f"{age_of(p)} / {GENDERS.get(p['gender'])}", "Mobile": p["mobile"],
                   "ABHA address": p["abha_address"] or "", "ABHA verified": p["abha_verified"],
                   "Registered": fmt_date(p["created_at"])})
term = query.strip()
if not items and can("patient:create") and abha_fetch.looks_like_abha(term):
    with st.container(border=True):
        st.info(f"No patient with ABHA {term} is registered at this hospital. Ask the patient to approve sharing "
                "their basic details from ABDM; nothing is shown until they approve.", icon=":material/info:")
        st.button("Ask patient to share details", type="primary", icon=":material/send:", key="patients_abha_ask",
                  on_click=abha_fetch.start_from, args=(term,))
if st.session_state.pop("abha_go_register", False):
    go("app_pages/patient_register.py")
open_link("Open patient", items, "patients_open", lambda p: f"{p['full_name']} · {p['patient_code']} · {p['mobile']}", PATIENT)
