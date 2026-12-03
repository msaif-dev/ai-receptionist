"""Operator view (FR-36, FR-38, NFR-16/17/19): every business, alerts, billing, onboarding, keys."""

from __future__ import annotations

import datetime as dt
from functools import partial

import pandas as pd
import streamlit as st
import yaml

from ui.lib import charts
from ui.lib.common import call, pct, require_api


def render() -> None:
    a = require_api()
    if not a.is_admin:
        st.error("Operator only.")
        return
    st.title("All businesses")
    tab_overview, tab_bill, tab_alerts, tab_new, tab_access, tab_jobs = st.tabs(
        ["Overview", "Billing", "Alerts", "Add a business", "Access and integrations", "Jobs"])

    with tab_overview:
        met = call(lambda: a.admin("GET", "/admin/metrics", days=30))
        if met:
            df = pd.DataFrame(met["tenants"])
            df["completion"] = df["booking_completion_rate"].map(pct)
            st.dataframe(df[["name", "status", "calls", "minutes_this_month", "minutes_cap", "cost_usd",
                             "cost_per_minute", "appointments_created", "completion", "tool_errors",
                             "missed_call_texts", "voice_turn_latency_ms"]].rename(columns={
                "name": "Business", "status": "Status", "calls": "Calls (30d)", "minutes_this_month": "Minutes this month",
                "minutes_cap": "Cap", "cost_usd": "Cost $ (30d)", "cost_per_minute": "$/min",
                "appointments_created": "Bookings", "completion": "Completion", "tool_errors": "Tool errors",
                "missed_call_texts": "Missed-call texts", "voice_turn_latency_ms": "Avg response ms"}),
                hide_index=True, width="stretch")
            left, right = st.columns(2)
            with left:
                st.subheader("Minutes used this month")
                st.altair_chart(charts.ranked_bars(df.rename(columns={"name": "business"}), "business",
                                                   "minutes_this_month", "Minutes"), width="stretch")
            with right:
                st.subheader("Cost per minute (30 days)")
                cpm = df.dropna(subset=["cost_per_minute"]).rename(columns={"name": "business"})
                if cpm.empty:
                    st.caption("No voice calls with cost data yet.")
                else:
                    st.altair_chart(charts.ranked_bars(cpm, "business", "cost_per_minute", "US$ per minute",
                                                       fmt="$.3f", reference=0.15, reference_label="target $0.15"),
                                    width="stretch")
            tools = pd.DataFrame([{"tool": k, **v} for k, v in met["tools"].items()])
            if not tools.empty:
                st.subheader("Response times of the booking service")
                st.caption("Target: 95% of tool responses under 800 ms. 'model_turn' is the chat model's own time.")
                st.dataframe(tools.rename(columns={"tool": "Step", "count": "Count", "p50_ms": "Median ms",
                                                   "p95_ms": "95th pct ms", "errors": "Errors"}),
                             hide_index=True, width="stretch")
            for t in met["tenants"]:
                c1, c2 = st.columns([4, 1])
                c1.markdown(f"**{t['name']}** · {t['status']}")
                target = "paused" if t["status"] == "active" else "active"
                if c2.button("Pause" if target == "paused" else "Resume", key=f"st{t['id']}", width="stretch"):
                    if call(partial(a.admin, "POST", f"/admin/tenants/{t['id']}/status", {"status": target})):
                        st.rerun()

    with tab_bill:
        month = st.text_input("Month (YYYY-MM)", dt.date.today().strftime("%Y-%m"))
        rows = call(lambda: a.admin("GET", "/admin/billing", month=month))
        if rows:
            df = pd.DataFrame(rows)
            st.dataframe(df[["name", "voice_calls", "voice_minutes", "included_minutes", "overage_minutes", "sms_sent",
                             "monthly_fee", "overage_charge", "sms_charge", "invoice_amount", "vendor_voice_cost",
                             "margin", "currency"]].rename(columns=lambda c: c.replace("_", " ").capitalize()),
                         hide_index=True, width="stretch")
            csv = call(lambda: a.admin("GET", "/admin/billing.csv", month=month))
            if csv:
                st.download_button("Download CSV", csv, file_name=f"usage-{month}.csv", mime="text/csv")

    with tab_alerts:
        rows = call(lambda: a.get("/api/v1/portal/alerts", limit=200)) or []
        if not rows:
            st.success("No alerts.")
        else:
            st.dataframe(pd.DataFrame(rows).rename(columns=str.title), hide_index=True, width="stretch")

    with tab_new:
        st.caption("Copies a demo business as a starting point. Change every value before going live "
                   "(docs/ONBOARDING.md).")
        src = st.selectbox("Start from", [t["id"] for t in st.session_state.get("tenants", [])])
        c1, c2, c3 = st.columns(3)
        new_id = c1.text_input("New business id (lower-case, dashes)")
        new_name = c2.text_input("Business name")
        tz = c3.text_input("Timezone", "Europe/London")
        number = st.text_input("Number the assistant answers (E.164, optional for now)")
        if st.button("Create business", type="primary", disabled=not (new_id and new_name)):
            base = call(lambda: a.admin("GET", f"/admin/tenants/{src}"))
            if base:
                base.update(id=new_id, name=new_name, timezone=tz, phone_number=number or None, status="active")
                base["greeting"] = f"Thank you for calling {new_name}. I'm {base['assistant_name']}, an AI assistant. " \
                                   "How can I help you today?"
                if call(lambda: a.admin("PUT", f"/admin/tenants/{new_id}", base), success=f"Created {new_id}."):
                    me = call(lambda: a.get("/api/v1/portal/me"))
                    if me:
                        st.session_state["tenants"] = me["tenants"]
                    st.code(yaml.safe_dump(base, sort_keys=False)[:1500], language="yaml")

    with tab_access:
        ids = [t["id"] for t in st.session_state.get("tenants", [])]
        tid = st.selectbox("Business", ids, key="access_tid")
        st.markdown("**Owner sign-in**")
        pw = st.text_input("New owner password (12+ characters)", type="password", key="owner_pw")
        if st.button("Set owner password", disabled=len(pw) < 12):
            call(lambda: a.admin("POST", f"/admin/tenants/{tid}/dashboard-password", {"password": pw}),
                 success=f"Owner can sign in as '{tid}'.")
        st.markdown("**API key** for the business's own systems")
        if st.button("Create API key"):
            res = call(lambda: a.admin("POST", f"/admin/tenants/{tid}/api-keys", {"label": "ui"}))
            if res:
                st.code(res["api_key"])
                st.caption("Shown once. Store it in the business's secret store.")
        st.markdown("**Google Calendar** (the business connects its own account)")
        if st.button("Get connection link"):
            res = call(lambda: a.admin("GET", f"/admin/tenants/{tid}/google/connect"))
            if res:
                st.link_button("Open Google sign-in", res["auth_url"])
                st.caption(f"Send this link to the business. Redirect URI to register: {res['redirect_uri']}")
        st.markdown("**CRM credentials** (stored encrypted)")
        kind = st.selectbox("Credential", ["hubspot_token", "crm_webhook_secret"])
        secret = st.text_input("Value", type="password", key="cred_val")
        if st.button("Store credential", disabled=len(secret) < 8):
            call(lambda: a.admin("PUT", f"/admin/tenants/{tid}/credentials/{kind}", {"secret": secret}),
                 success="Stored.")
        stored = call(lambda: a.admin("GET", f"/admin/tenants/{tid}/credentials"))
        if stored is not None:
            st.caption("Stored: " + (", ".join(stored["stored"]) or "none"))

    with tab_jobs:
        st.caption("Background jobs run every 30 seconds on their own. Run them now to see results immediately.")
        if st.button("Run all jobs now"):
            res = call(lambda: a.admin("POST", "/admin/jobs/run"))
            if res:
                st.json(res)
        ids = [t["id"] for t in st.session_state.get("tenants", [])]
        tid = st.selectbox("Outbound calls for", ids, key="ob_tid")
        rows = call(lambda: a.get(a.t(tid, "/outbound-calls"))) or []
        if rows:
            st.dataframe(pd.DataFrame(rows).rename(columns=str.title), hide_index=True, width="stretch")
        else:
            st.caption("No outbound calls. Turn them on in Settings > Advanced (outbound.enabled).")
