import json

import streamlit as st

from ui import fmt_datetime, paged_table

with st.container(horizontal=True, vertical_alignment="bottom"):
    action = st.text_input("Action starts with", key="audit_action", placeholder="for example auth. or patient.")
    entity = st.text_input("Entity type", key="audit_entity", placeholder="for example patient")
paged_table(
    "/audit-logs", "audit_page", alt="Audit log", caption="{total} event(s)", page_size=50,
    action=action.strip(), entity_type=entity.strip(),
    row=lambda a: {"When": fmt_datetime(a["created_at"]), "User": a.get("user_name") or "—", "Action": a["action"],
                   "Entity": f"{a.get('entity_type') or ''} {a.get('entity_id') or ''}".strip(),
                   "Details": json.dumps(a["details"]) if a.get("details") else "", "IP": a.get("ip_address") or ""})
