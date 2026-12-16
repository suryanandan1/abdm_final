import streamlit as st

import api
from ui import HOSPITAL_FIELDS, NETWORK_HOSPITAL, go, load, open_link, run, show_flash_inline, stripped, text_inputs

# ABDM IDs get their own row with simulation hints below
FIELDS = [(k, label) for k, label in HOSPITAL_FIELDS if not k.startswith("abdm_")]


@st.dialog("Add hospital", width="large")
def add_hospital() -> None:
    with st.form("add_hospital", border=False):
        c1, c2 = st.columns([1, 2])
        code = c1.text_input("Code (patient ID prefix) *", help="2-10 letters/digits, e.g. LKH; cannot be changed later")
        values = {"name": c2.text_input("Hospital name *"), **text_inputs(FIELDS[1:])}
        c1, c2 = st.columns(2)
        hip_id = c1.text_input("ABDM HIP ID", help="Blank in simulation: SIM_HIP_<code>")
        hiu_id = c2.text_input("ABDM HIU ID", help="Blank in simulation: SIM_HIU_<code>")
        st.markdown("**First administrator (optional)**")
        c1, c2, c3 = st.columns(3)
        admin_user = c1.text_input("Username")
        admin_name = c2.text_input("Full name")
        admin_password = c3.text_input("Password", type="password", help="At least 8 characters with letters and digits")
        saved = st.form_submit_button("Add hospital", type="primary")
    if saved:
        body = {**stripped(values), "code": code.strip(),
                "abdm_hip_id": hip_id.strip() or None, "abdm_hiu_id": hiu_id.strip() or None,
                "admin": {"username": admin_user.strip(), "full_name": admin_name.strip(), "password": admin_password}
                if admin_user.strip() else None}
        created = run(lambda: api.post("/network/hospitals", body), "Hospital added.")
        if isinstance(created, dict):
            go(NETWORK_HOSPITAL, id=created["id"])
        show_flash_inline()


hospitals = load(lambda: api.get("/network/hospitals"))
if st.button("Add hospital", type="primary", icon=":material/add:"):
    add_hospital()
st.dataframe([{"Hospital": h["name"], "Code": h["code"], "Active": h["is_active"], "City": h.get("city") or "",
               "HIP ID": h.get("abdm_hip_id") or "", "HIU ID": h.get("abdm_hiu_id") or "",
               "Administrators": ", ".join(a["username"] for a in h["admins"]), "Staff": h["stats"]["staff"],
               "Doctors": h["stats"]["doctors"], "Patients": h["stats"]["patients"],
               "Shared records": h["stats"]["shared_records"]} for h in hospitals], hide_index=True, alt="Hospitals")
open_link("Open hospital", hospitals, "network_open", lambda h: f"{h['name']} ({h['code']})", NETWORK_HOSPITAL)
