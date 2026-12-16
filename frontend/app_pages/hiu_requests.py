from datetime import date, timedelta

import streamlit as st

import api
from ui import (HI_LABEL, can, fmt_date, fmt_datetime, hi_labels, load, metric_row, patient_banner, patient_picker,
                show_error, status_badge, user)

SENT, NEW = "Requests sent", "New request"


def requests_sent(dash: dict) -> None:
    if dash["mode"] == "simulation":
        st.caption("Simulation: the ABDM consent manager is simulated. Records come from the other hospitals on this "
                   "network that linked records to the patient's ABHA address.")
    c = dash["counts"]
    metric_row({"New today": c["new_today"], "Waiting for patient": c["pending_consent"], "Records received": c["received"],
                "Denied": c["denied"], "Failed / ended": c["failed"], "Stored records": c["records"]})

    if note := st.session_state.pop("hiu_note", None):
        (st.success if note[0] else st.error)(note[1])

    status_filter = st.segmented_control(
        "Show", ["All", "Waiting for patient", "Received", "Denied / ended"], default="All", key="hiu_filter")
    statuses = {"Waiting for patient": "pending_consent", "Received": "received",
                "Denied / ended": "denied,revoked,failed,expired"}.get(status_filter or "All")
    items = load(lambda: api.get("/hiu/requests", status=statuses, page_size=100))["items"]
    if not items:
        st.info("No requests yet." + (f" Create one on **{NEW}**." if can("hiu:request") else ""), icon=":material/info:")
        st.stop()

    st.dataframe(
        [{"Created": fmt_datetime(r["created_at"]), "Patient": r["patient"]["full_name"], "ABHA": r["abha_address"],
          "Records requested": hi_labels(r["hi_types"]), "Purpose": dash["purposes"].get(r["purpose_code"], r["purpose_code"]),
          "Status": r["status"].replace("_", " "), "What is happening": r["status_message"] or ""} for r in items],
        hide_index=True, alt="Consent requests sent")

    by_id = {r["id"]: r for r in items}
    request_id = st.selectbox(
        "Open request", list(by_id), key="hiu_open",
        format_func=lambda i: f"#{i} · {by_id[i]['patient']['full_name']} · {fmt_datetime(by_id[i]['created_at'])} · "
                              f"{by_id[i]['status'].replace('_', ' ')}")
    detail = load(lambda: api.get(f"/hiu/requests/{request_id}"))
    r = detail["request"]

    st.subheader("Request detail", anchor=False)
    patient_banner(r["patient"])
    with st.container(border=True):
        with st.container(horizontal=True, vertical_alignment="center"):
            status_badge(r["status"])
            st.markdown(r["status_message"] or "")
        st.markdown(f"Requested by **{detail['requester']}** · {hi_labels(r['hi_types'])} · "
                    f"{fmt_date(r['date_from'])} – {fmt_date(r['date_to'])} · data deleted {fmt_date(r['data_erase_at'])}")
        if r.get("reason"):
            st.markdown(f"**Reason:** {r['reason']}")
        # Consent is the patient's decision: staff cannot grant, deny or revoke it (the backend refuses too).
        if r["status"] == "pending_consent":
            st.info(f"Waiting for the patient. Only the patient can approve or deny this: they sign in with their ABHA "
                    f"address ({r['abha_address']}) and open Consent requests.", icon=":material/lock_person:")

    left, right = st.columns(2)
    with left, st.container(border=True):
        st.markdown("**Consent artefacts**")
        if not detail["artefacts"]:
            st.caption("None yet. Nothing can be retrieved until the patient grants consent.")
        for a in detail["artefacts"]:
            with st.container(horizontal=True, vertical_alignment="center"):
                status_badge(a["status"])
                st.markdown(f"**{a['hip_name'] or a['hip_id']}** · {hi_labels(a['hi_types'])} · {a['care_contexts']} record(s)")
    with right, st.container(border=True):
        st.markdown("**Timeline**")
        for t in detail["timeline"]:
            icon = {"success": ":material/check_circle:", "failed": ":material/cancel:"}.get(t["status"], ":material/pending:")
            st.markdown(f"{icon} {fmt_datetime(t['at'])} · {t['message']}")


def new_request(dash: dict) -> None:
    own = user().get("doctor_id")
    if can("doctor:read"):
        doctors = load(lambda: api.get("/doctors", is_active=True, page_size=100))["items"]
    elif own:  # a doctor requests in their own name and does not see the hospital's other doctors
        doctors = [{"id": own, "full_name": user()["full_name"], "registration_number": None}]
    else:
        st.warning("Your account is not linked to an active doctor profile, so you cannot send a consent request.",
                   icon=":material/warning:")
        st.stop()

    patient = patient_picker("hiu_new")
    if patient is None:
        st.stop()
    patient_banner(patient)
    if not patient.get("abha_address") or not patient["abha_verified"]:
        st.warning("This patient's ABHA address is not verified. Verify it on the ABDM HIP page before requesting records.",
                   icon=":material/warning:")
        st.stop()

    doctor_ids = [d["id"] for d in doctors]
    with st.form("hiu_new_form"):
        doctor = st.selectbox("Requesting doctor", doctor_ids, index=doctor_ids.index(own) if own in doctor_ids else 0,
                              format_func=lambda i: next(d["full_name"] + (f" ({d['registration_number']})" if d["registration_number"] else "")
                                                         for d in doctors if d["id"] == i),
                              disabled=not can("doctor:read"))
        reason = st.text_area("Clinical reason (why the records are needed)", max_chars=500)
        purpose = st.selectbox("Purpose", list(dash["purposes"]), format_func=lambda k: dash["purposes"][k])
        hi_types = st.pills("Record categories", dash["hi_types"], selection_mode="multi",
                            default=["OPConsultation", "Prescription", "DiagnosticReport"],
                            format_func=lambda t: HI_LABEL.get(t, t))
        with st.container(horizontal=True):
            date_from = st.date_input("Records from", date.today() - timedelta(days=365 * 3))
            date_to = st.date_input("Records to", date.today())
            erase_at = st.date_input("Delete received data on", date.today() + timedelta(days=30))
        submitted = st.form_submit_button("Send consent request to the patient", type="primary", icon=":material/send:")

    if submitted:
        if not hi_types:
            st.error("Choose at least one record category.")
        elif date_from > date_to:
            st.error("'Records from' must be on or before 'Records to'.")
        else:
            try:
                api.post("/hiu/requests", {
                    "patient_id": patient["id"], "requester_doctor_id": doctor, "purpose_code": purpose, "hi_types": hi_types,
                    "date_from": date_from.isoformat(), "date_to": date_to.isoformat(), "erase_at": erase_at.isoformat(),
                    "reason": reason.strip() or None})
            except api.ApiError as exc:
                show_error(exc)
            else:
                st.session_state.hiu_new_done = patient["abha_address"]
                st.rerun()


dash = load(lambda: api.get("/hiu/dashboard"))
sections = [SENT, NEW] if can("hiu:request") else [SENT]
# Set before the switcher is drawn: after sending a request, go back to the list, where it now shows first.
# The patient page's "Request records (HIU)" button sets it to NEW.
if done := st.session_state.pop("hiu_new_done", None):
    st.session_state.hiu_section = SENT
    st.success(f"Consent request sent to {done}. It is now listed below.", icon=":material/send:")
if st.session_state.get("hiu_section") not in sections:
    st.session_state.hiu_section = SENT
section = st.segmented_control("Section", sections, key="hiu_section") or SENT
(new_request if section == NEW else requests_sent)(dash)
