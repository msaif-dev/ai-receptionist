"""Customers: who has been in touch, their language, verification and opt-outs."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from ui.lib.common import call, pick_tenant, require_api


def render() -> None:
    a = require_api()
    tid = pick_tenant()
    st.title("Customers")
    q = st.text_input("Search name or phone")
    rows = call(lambda: a.get(a.t(tid, "/callers"), q=q or None)) or []
    if not rows:
        st.info("No customers yet.")
    else:
        st.dataframe(pd.DataFrame(rows)[["name", "phone", "email", "language", "appointments", "verified",
                                         "sms_opted_out", "calls_opted_out"]].rename(columns={
            "name": "Name", "phone": "Phone", "email": "Email", "language": "Language", "appointments": "Appointments",
            "verified": "Number verified", "sms_opted_out": "No texts", "calls_opted_out": "No calls"}),
            hide_index=True, width="stretch")
    if a.is_admin:
        with st.expander("Erase a customer (GDPR request)"):
            st.caption("Removes their name, number, email, transcripts, message texts and notes, and asks the voice "
                       "platform to delete their recordings. Appointment times stay as the business record. "
                       "This can't be undone.")
            phone = st.text_input("Their phone number", key="erase_phone")
            confirm = st.checkbox("I understand this can't be undone", key="erase_ok")
            if st.button("Erase", type="primary", disabled=not (phone and confirm)):
                res = call(lambda: a.admin("DELETE", f"/admin/tenants/{tid}/callers/{phone}"))
                if res:
                    st.success(f"Erased. Recordings deleted at the voice platform: {res['voice_platform_calls_deleted']}.")
