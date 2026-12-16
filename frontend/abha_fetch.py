"""Registration desk: get a patient's basic details from ABDM after the patient approves in their ABHA app (no OTP).

State kept in st.session_state:
  abha_request             the current request as the backend returns it (pending / approved / denied / expired)
  register_pending         form values to show in the registration form (also used by the duplicate check)
  register_abha_request_id the approved request the form values came from; sent with the registration so the
                           backend marks the ABHA verified
"""
import streamlit as st

import api
from ui import GENDERS, PATIENT, fmt_date, fmt_datetime, show_error

FORM_FIELDS = ("full_name", "gender", "date_of_birth", "mobile", "address_line", "city", "state", "pincode",
               "abha_number", "abha_address")


def _send_request() -> None:
    identifier = (st.session_state.get("abha_lookup_id") or "").strip()
    if not identifier:
        st.session_state.abha_error = "Enter the patient's ABHA address or ABHA number."
        return
    try:
        st.session_state.abha_request = api.post("/abha-profile/requests", {"identifier": identifier})
    except api.ApiError as exc:
        st.session_state.abha_error = str(exc)


def _use_details() -> None:
    request = st.session_state.abha_request
    st.session_state.register_pending = {k: request["profile"].get(k) for k in FORM_FIELDS}
    st.session_state.register_abha_request_id = request["id"]
    st.session_state.pop("abha_request", None)
    st.session_state.pop("register_duplicates", None)


def looks_like_abha(text: str) -> bool:
    digits = text.replace("-", "").replace(" ", "")
    return "@" in text or (digits.isdigit() and len(digits) == 14)


def start_from(identifier: str) -> None:
    """Button callback (e.g. on the Patients page): send the request, then the registration page shows its progress."""
    clear()
    st.session_state.abha_lookup_id = identifier.strip()
    _send_request()
    st.session_state.abha_go_register = True


def clear() -> None:
    for key in ("abha_request", "register_abha_request_id", "register_pending", "abha_lookup_id"):
        st.session_state.pop(key, None)


@st.fragment(run_every=3)
def _wait_for_patient(request_id: int) -> None:
    """Check every few seconds whether the patient has answered; rerun the page when they have."""
    try:
        latest = api.get(f"/abha-profile/requests/{request_id}")
    except api.ApiError as exc:
        show_error(exc)
        return
    if latest["status"] != "pending":
        st.session_state.abha_request = latest
        st.rerun()
    st.caption(f":material/schedule: Waiting… this request expires at {fmt_datetime(latest['expires_at'])}.")


def _profile_summary(p: dict) -> None:
    dob = fmt_date(p.get("date_of_birth")) if p.get("date_of_birth") else f"born {p.get('year_of_birth') or '—'}"
    place = ", ".join(x for x in (p.get("address_line"), p.get("city"), p.get("state"), p.get("pincode")) if x)
    st.markdown(f"**{p.get('full_name')}** · {GENDERS.get(p.get('gender'), p.get('gender') or '—')} · {dob}  \n"
                f":material/call: {p.get('mobile') or 'no mobile shared'}  \n"
                f":material/home: {place or 'no address shared'}  \n"
                f":material/badge: ABHA {p.get('abha_address')} · {p.get('abha_number') or 'no ABHA number'}")


def panel() -> None:
    """The 'Get details from ABHA' box at the top of the registration page."""
    with st.container(border=True):
        st.markdown("**:material/verified_user: Get details from ABHA**")
        if error := st.session_state.pop("abha_error", None):
            st.error(error, icon=":material/error:")
        request = st.session_state.get("abha_request")

        if request is None:
            st.caption("Enter the patient's ABHA address or number. ABDM asks the patient to approve in their ABHA app; "
                       "their name, gender, date of birth, mobile and address are shared only if they approve. No OTP.")
            with st.container(horizontal=True, vertical_alignment="bottom"):
                st.text_input("ABHA address or ABHA number", key="abha_lookup_id",
                              placeholder="name@abdm or 91-1234-5678-9012")
                st.button("Ask patient to share", type="primary", icon=":material/send:", on_click=_send_request,
                          key="abha_send")
            return

        status = request["status"]
        if status == "pending":
            st.info(request["message"], title=f"Request sent to {request['abha_address']}", icon=":material/smartphone:")
            st.caption("Only the patient can approve: they sign in to their ABHA app (in this system: the patient "
                       "portal with their ABHA address → Consent requests) and tap Approve. Hospital staff cannot "
                       "approve on the patient's behalf.")
            _wait_for_patient(request["id"])
            st.button("Cancel", icon=":material/undo:", on_click=clear, key="abha_cancel")
        elif status == "approved":
            st.success(request["message"], title="Patient approved", icon=":material/check_circle:")
            _profile_summary(request["profile"])
            existing = request.get("existing_patient")
            if existing:
                st.warning(f"{existing['full_name']} is already registered at this hospital as "
                           f"{existing['patient_code']}. Open that record instead of registering again.",
                           icon=":material/warning:")
            with st.container(horizontal=True):
                if existing:
                    st.page_link(PATIENT, label=f"Open {existing['patient_code']}",
                                 query_params={"id": str(existing["id"])}, icon=":material/open_in_new:")
                else:
                    st.button("Use these details", type="primary", icon=":material/input:", on_click=_use_details,
                              key="abha_use")
                st.button("Start over", icon=":material/restart_alt:", on_click=clear, key="abha_restart")
        else:  # denied, expired, used
            st.warning(request.get("message") or f"The request is {status}.", title=f"Request {status}",
                       icon=":material/block:")
            st.button("Send a new request", icon=":material/restart_alt:", on_click=clear, key="abha_retry")


def notice() -> None:
    """Shown above the form when its values came from ABDM."""
    if st.session_state.get("register_abha_request_id"):
        with st.container(horizontal=True, vertical_alignment="center"):
            st.success("Details filled in from ABDM with the patient's approval. Complete the rest and register: "
                       "the ABHA will be marked verified. Keep the ABHA address and number as shared.",
                       icon=":material/verified:")
            st.button("Clear", icon=":material/close:", on_click=clear, key="abha_clear_form")
