import streamlit as st

import api

st.space("large")
_, middle, _ = st.columns([1, 1.3, 1])
with middle:
    st.title("ABDM Hospital", anchor=False, icon=":material/local_hospital:", text_alignment="center")
    st.caption("Hospital records and ABDM health data exchange in one place.", text_alignment="center")
    st.space("small")
    if reason := st.session_state.pop("signed_out_reason", None):
        st.info(reason, icon=":material/schedule:")

    with st.form("login", border=True):
        st.subheader("Sign in", anchor=False)
        username = st.text_input("Username or ABHA address", key="login_username",
                                 placeholder="e.g. dr.sharma or name@abdm", icon=":material/person:")
        password = st.text_input("Password", type="password", key="login_password", icon=":material/lock:")
        submitted = st.form_submit_button("Sign in", type="primary", icon=":material/login:", width="stretch")
    st.caption("Staff sign in with their username. Patients sign in with their ABHA address.", text_alignment="center")

    if submitted:
        try:
            result = api.login(username.strip(), password)
        except api.ApiError as exc:
            st.error(str(exc), icon=":material/error:")
        else:
            st.session_state.auth = {"token": result["access_token"], "user": result["user"]}
            st.rerun()
