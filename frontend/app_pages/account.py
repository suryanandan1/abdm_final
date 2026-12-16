import streamlit as st

import api
from ui import fmt_datetime, show_error, user

u = user()
st.caption(f"{u['full_name']} · {u['username']} · {u['role_name']}" + (f" · {u['hospital_name']}" if u.get("hospital_name") else "")
           + (f" · last sign-in {fmt_datetime(u['last_login_at'])}" if u.get("last_login_at") else ""))

left, _ = st.columns(2)
with left, st.container(border=True):
    st.markdown("**Change password**")
    with st.form("change_password", border=False, clear_on_submit=True):
        current = st.text_input("Current password", type="password")
        new = st.text_input("New password", type="password", help="At least 8 characters with letters and digits")
        repeat = st.text_input("Repeat new password", type="password")
        changed = st.form_submit_button("Change password", type="primary")
    if changed:
        if new != repeat:
            st.error("The two new passwords differ.")
        else:
            try:
                result = api.post("/auth/change-password", {"current_password": current, "new_password": new})
            except api.ApiError as exc:
                show_error(exc)
            else:
                # The backend ends every other session and issues a new token for this one.
                st.session_state.auth = {"token": result["access_token"], "user": result["user"]}
                st.success("Password changed. Other devices were signed out.")

with st.container(border=True):
    st.markdown("**Sessions**")
    st.caption("Sign out of this app on every device and browser, including this one.")
    if st.button("Sign out everywhere", icon=":material/devices:"):
        api.logout(everywhere=True)
        st.rerun()
