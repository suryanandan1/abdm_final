import streamlit as st

import api
from ui import HOSPITAL_FIELDS, can, fmt_datetime, load, run, stripped, text_inputs

h = load(lambda: api.get("/hospital"))
editable = can("hospital:update")
st.caption(f"Code {h['code']} (patient ID prefix) · created {fmt_datetime(h['created_at'])}")
with st.form("hospital_profile"):
    values = text_inputs(HOSPITAL_FIELDS, h, disabled=not editable)
    saved = st.form_submit_button("Save", type="primary", disabled=not editable)
if saved:
    run(lambda: api.put("/hospital", stripped(values)), "Hospital profile saved.")
    st.rerun()
