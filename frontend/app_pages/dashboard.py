from datetime import datetime

import streamlit as st

import api
from ui import PATIENT, abha_badge, can, fmt_datetime, load, user

data = load(lambda: api.get("/dashboard"))
s = data["stats"]

hour = datetime.now().hour
greeting = "Good morning" if hour < 12 else "Good afternoon" if hour < 17 else "Good evening"
st.caption(f"{greeting}, {user()['full_name']} · {datetime.now():%A, %d %B %Y}")


def metric(label: str, value, icon: str, help_text: str | None = None) -> None:
    st.metric(label, value, border=True, icon=icon, help=help_text)


st.subheader("Patients", anchor=False, icon=":material/group:")
with st.container(horizontal=True):
    metric("Total patients", s["total_patients"], ":material/groups:")
    metric("Registered today", s["patients_today"], ":material/person_add:")
    metric("ABHA verified", s["abha_verified_patients"], ":material/verified:")
    metric("Consultations today", s["consultations_today"], ":material/assignment:")

st.subheader("Work waiting", anchor=False, icon=":material/pending_actions:")
with st.container(horizontal=True):
    if can("document:read"):
        try:
            docs_waiting = api.get("/documents", status="pending_approval", page_size=1)["total"]
        except api.ApiError:
            docs_waiting = "–"
        metric("Documents to approve", docs_waiting, ":material/document_scanner:",
               "Uploaded documents submitted for a doctor's approval. Open Documents (OCR) → Awaiting approval.")
    metric("Active doctors", s["active_doctors"], ":material/medical_services:")
    metric("Active staff", s["active_staff"], ":material/badge:")

left, right = st.columns(2)
with left, st.container(border=True, height="stretch"):
    st.subheader("Recent patients", anchor=False, icon=":material/person_search:")
    if not data.get("recent_patients"):
        st.caption("No patients yet.")
    for p in data.get("recent_patients", []):
        with st.container(horizontal=True, vertical_alignment="center"):
            if can("patient:read"):
                st.page_link(PATIENT, label=f"{p['full_name']} · {p['patient_code']}", query_params={"id": str(p["id"])},
                             icon=":material/person:")
            else:
                st.markdown(f":material/person: {p['full_name']} · {p['patient_code']}")
            abha_badge(p)
with right, st.container(border=True, height="stretch"):
    st.subheader("Recent activity", anchor=False, icon=":material/history:")
    if not data.get("recent_activity"):
        st.caption("No activity you can see.")
    for a in data.get("recent_activity", []):
        with st.container(gap=None):
            st.markdown(f"**{a['action']}** · {a.get('user_name') or 'Unknown user'}")
            st.caption(fmt_datetime(a["created_at"]))
