"""Business settings (FR-33/34): edit without a redeploy. Owners see them; the operator changes them."""

from __future__ import annotations

import copy
from typing import Any

import pandas as pd
import streamlit as st
import yaml

from ui.lib.common import call, pick_tenant, require_api

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
LANGS = {"en": "English", "es": "Spanish", "ar": "Arabic", "ur": "Urdu"}
DAY_NAMES = dict(zip(DAYS, ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"], strict=True))


def _hours_df(hours: dict[str, list[list[str]]] | None) -> pd.DataFrame:
    rows = [{"day": DAY_NAMES[d], "opens": a, "closes": b} for d in DAYS for a, b in (hours or {}).get(d, [])]
    return pd.DataFrame(rows or [{"day": "Monday", "opens": "09:00", "closes": "17:00"}])


def _hours_from(df: pd.DataFrame) -> dict[str, list[list[str]]]:
    rev = {v: k for k, v in DAY_NAMES.items()}
    out: dict[str, list[list[str]]] = {}
    for r in df.dropna(subset=["day", "opens", "closes"]).to_dict("records"):
        out.setdefault(rev[r["day"]], []).append([str(r["opens"])[:5], str(r["closes"])[:5]])
    return {d: sorted(v) for d, v in out.items()}


def _save(a: Any, tid: str, cfg: dict[str, Any]) -> None:
    if call(lambda: a.put(a.t(tid, "/config"), cfg), success="Saved. The assistant uses the new settings from its "
                                                              "next conversation."):
        st.rerun()


def render() -> None:
    a = require_api()
    tid = pick_tenant()
    cfg = call(lambda: a.get(a.t(tid, "/config")))
    if cfg is None:
        return
    editable = a.is_admin
    st.title("Settings")
    if not editable:
        st.info("You can see your settings here. To change them, contact your operator.")
    new = copy.deepcopy(cfg)
    tabs = st.tabs(["Business", "Hours", "Services", "Questions", "Rules", "Advanced"])

    with tabs[0]:
        c1, c2 = st.columns(2)
        new["name"] = c1.text_input("Business name", cfg["name"], disabled=not editable)
        new["assistant_name"] = c2.text_input("Assistant name", cfg["assistant_name"], disabled=not editable)
        new["greeting"] = st.text_area("Greeting (said first on every call)", cfg["greeting"], disabled=not editable)
        new["recording_notice"] = st.text_input("Recording notice", cfg.get("recording_notice") or "",
                                                disabled=not editable) or None
        new["address"] = st.text_input("Address", cfg.get("address") or "", disabled=not editable) or None
        c1, c2, c3 = st.columns(3)
        new["business_phone"] = c1.text_input("Main line (calls forward here if the system fails)",
                                              cfg.get("business_phone") or "", disabled=not editable) or None
        new["transfer_number"] = c2.text_input("Transfer number (front desk)", cfg.get("transfer_number") or "",
                                               disabled=not editable) or None
        new["notification_email"] = c3.text_input("Email for call summaries and messages",
                                                  cfg.get("notification_email") or "", disabled=not editable) or None
        new["emergency_message"] = st.text_area("What to say in an emergency", cfg["emergency_message"],
                                                disabled=not editable)
        new["emergency_keywords"] = [k.strip() for k in st.text_input(
            "Emergency phrases (comma separated)", ", ".join(cfg["emergency_keywords"]),
            disabled=not editable).split(",") if k.strip()]

    with tabs[1]:
        st.caption("One row per opening period; add two rows for a day with a lunch break.")
        day_col = st.column_config.SelectboxColumn("Day", options=list(DAY_NAMES.values()), required=True)
        time_cfg = {"day": day_col, "opens": st.column_config.TextColumn("Opens (HH:MM)", required=True),
                    "closes": st.column_config.TextColumn("Closes (HH:MM)", required=True)}
        st.markdown("**Opening hours** (when appointments can be booked)")
        hours = st.data_editor(_hours_df(cfg["hours"]), num_rows="dynamic", column_config=time_cfg,
                               hide_index=True, disabled=not editable, key="hours_ed", width="stretch")
        new["hours"] = _hours_from(hours)
        st.markdown("**Staffed hours** (when calls can be transferred to a person)")
        staffed = st.data_editor(_hours_df(cfg.get("staffed_hours") or cfg["hours"]), num_rows="dynamic",
                                 column_config=time_cfg, hide_index=True, disabled=not editable, key="staffed_ed",
                                 width="stretch")
        new["staffed_hours"] = _hours_from(staffed)
        st.markdown("**Closed days**")
        hol = pd.DataFrame(cfg.get("holidays") or [], columns=["date", "note"])
        hol["date"] = pd.to_datetime(hol["date"]).dt.date
        hol = st.data_editor(hol, num_rows="dynamic", hide_index=True, disabled=not editable, key="hol_ed",
                             column_config={"date": st.column_config.DateColumn("Date", required=True),
                                            "note": st.column_config.TextColumn("Reason")},
                             width="stretch")
        new["holidays"] = [{"date": str(r["date"]), "note": r.get("note") or ""}
                           for r in hol.dropna(subset=["date"]).to_dict("records")]

    with tabs[2]:
        svc = pd.DataFrame(cfg["services"])
        svc["aliases"] = svc["aliases"].map(lambda v: ", ".join(v or []))
        svc = st.data_editor(svc[["id", "name", "duration_minutes", "buffer_minutes", "price", "aliases", "active"]],
                             num_rows="dynamic", hide_index=True, disabled=not editable, key="svc_ed",
                             width="stretch", column_config={
                                 "id": st.column_config.TextColumn("Id", required=True),
                                 "name": st.column_config.TextColumn("Name", required=True),
                                 "duration_minutes": st.column_config.NumberColumn("Minutes", min_value=5, step=5),
                                 "buffer_minutes": st.column_config.NumberColumn("Buffer after", min_value=0, step=5),
                                 "price": st.column_config.TextColumn("Price (only said if prices are on)"),
                                 "aliases": st.column_config.TextColumn("Other names callers use"),
                                 "active": st.column_config.CheckboxColumn("Offered")})
        new["services"] = [{"id": r["id"], "name": r["name"], "duration_minutes": int(r["duration_minutes"] or 30),
                            "buffer_minutes": int(r["buffer_minutes"] or 0), "price": r.get("price") or None,
                            "aliases": [x.strip() for x in str(r.get("aliases") or "").split(",") if x.strip()],
                            "active": bool(r.get("active", True))}
                           for r in svc.dropna(subset=["id", "name"]).to_dict("records")]
        new["price_list_enabled"] = st.toggle("The assistant may quote these prices", cfg["price_list_enabled"],
                                              disabled=not editable)

    with tabs[3]:
        st.caption("The assistant only answers from these. Anything else gets \"I don't know\" and an offer to "
                   "transfer or take a message.")
        faqs = pd.DataFrame(cfg.get("faqs") or [], columns=["question", "answer", "keywords"])
        faqs["keywords"] = faqs["keywords"].map(lambda v: ", ".join(v or []) if isinstance(v, list) else (v or ""))
        faqs = st.data_editor(faqs, num_rows="dynamic", hide_index=True, disabled=not editable, key="faq_ed",
                              width="stretch", column_config={
                                  "question": st.column_config.TextColumn("Question", required=True),
                                  "answer": st.column_config.TextColumn("Answer", required=True, width="large"),
                                  "keywords": st.column_config.TextColumn("Keywords")})
        new["faqs"] = [{"question": r["question"], "answer": r["answer"],
                        "keywords": [x.strip() for x in str(r.get("keywords") or "").split(",") if x.strip()]}
                       for r in faqs.dropna(subset=["question", "answer"]).to_dict("records")]
        new["transfer_topics"] = [x.strip() for x in st.text_input(
            "Topics always passed to a person (comma separated)", ", ".join(cfg.get("transfer_topics") or []),
            disabled=not editable).split(",") if x.strip()]

    with tabs[4]:
        r = cfg["rules"]
        c1, c2, c3, c4 = st.columns(4)
        new["rules"] = {
            "min_notice_minutes": c1.number_input("Minimum notice (minutes)", 0, 10080, r["min_notice_minutes"],
                                                  disabled=not editable),
            "max_days_ahead": c2.number_input("Book up to (days ahead)", 1, 730, r["max_days_ahead"],
                                              disabled=not editable),
            "cancellation_cutoff_hours": c3.number_input("Cancellation cut-off (hours)", 0, 720,
                                                         r["cancellation_cutoff_hours"], disabled=not editable),
            "slot_step_minutes": c4.number_input("Slot step (minutes)", 5, 240, r["slot_step_minutes"], step=5,
                                                 disabled=not editable),
        }
        c1, c2 = st.columns(2)
        new["reminders_hours_before"] = [int(x) for x in c1.multiselect(
            "Text reminders (hours before)", [1, 2, 4, 12, 24, 48, 72], cfg["reminders_hours_before"],
            disabled=not editable)]
        new["languages"] = c2.multiselect("Languages", ["en", "es", "ar", "ur"], cfg["languages"],
                                          format_func=lambda c: LANGS[c], disabled=not editable) or ["en"]
        new["missed_call_text_back"] = st.toggle("Text callers whose call was missed or dropped",
                                                 cfg["missed_call_text_back"], disabled=not editable)
        new["chat_phone_verification"] = st.toggle("Web chat: confirm phone numbers with a texted code",
                                                   cfg["chat_phone_verification"], disabled=not editable)

    with tabs[5]:
        st.caption("Every setting, including voice, calendar, queue, outbound calls, CRM and plan. Same format as "
                   f"tenants/{tid}.yaml.")
        text = st.text_area("Configuration (YAML)", yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True),
                            height=500, disabled=not editable, key="yaml_ed")
        if editable and st.button("Save advanced settings", key="save_yaml"):
            try:
                data = yaml.safe_load(text) or {}
            except yaml.YAMLError as exc:
                st.error(f"Not valid YAML: {exc}")
            else:
                _save(a, tid, data)

    if editable:
        st.divider()
        st.caption("Saves the Business, Hours, Services, Questions and Rules tabs. Everything is checked before it "
                   "is applied; nothing changes if a value is invalid.")
        if st.button("Save changes", type="primary"):
            _save(a, tid, new)
