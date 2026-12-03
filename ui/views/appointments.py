"""Appointments: find, book, move, cancel, and mark completed or no-show."""

from __future__ import annotations

import datetime as dt

import pandas as pd
import streamlit as st

from ui.lib.common import call, pick_tenant, require_api, tool_result

STATUS_LABELS = {"booked": "Booked", "cancelled": "Cancelled", "completed": "Completed", "no_show": "No-show"}


def _services(cfg: dict) -> list[str]:
    return [s["name"] for s in cfg.get("services", []) if s.get("active", True)]


def _providers(cfg: dict) -> list[str]:
    return [p["name"] for p in cfg.get("providers", []) if p.get("active", True)]


def _slot_picker(a, tid: str, service: str, provider: str | None, key: str) -> str | None:
    """Pick a day, show free slots from the booking service, return the chosen slot's start."""
    day = st.date_input("Day", value=dt.date.today() + dt.timedelta(days=1), key=f"{key}_day")
    res = call(lambda: a.get(a.t(tid, "/availability"), service=service, date=day.isoformat(), provider=provider))
    if not res:
        return None
    if res.get("status") not in ("ok", "no_availability"):
        st.warning(res.get("message", res.get("status")))
        return None
    slots = res.get("slots") or []
    if not slots:
        st.info(res.get("message", "No free slots."))
        return None
    if res.get("message", "").startswith("Nothing is free") or "closed" in res.get("message", ""):
        st.caption(res["message"].split(" Available:")[0])
    labels = {s["start"]: s["spoken"] + (f" · {s['provider']}" if s.get("provider") else "") for s in slots}
    return st.radio("Free slots", list(labels), format_func=labels.get, key=f"{key}_slot")


def render() -> None:
    a = require_api()
    tid = pick_tenant()
    st.title("Appointments")
    cfg = call(lambda: a.get(a.t(tid, "/config"))) or {}

    tab_list, tab_new = st.tabs(["Find and change", "New booking"])
    with tab_list:
        c1, c2, c3 = st.columns([1, 1, 2])
        scope = c1.selectbox("When", ["upcoming", "past", "all"], format_func=str.title)
        status = c2.selectbox("Status", ["", "booked", "cancelled", "completed", "no_show"],
                              format_func=lambda s: STATUS_LABELS.get(s, "Any"))
        q = c3.text_input("Search name, phone or reference")
        rows = call(lambda: a.get(a.t(tid, "/appointments"), scope=scope, status=status or None, q=q or None)) or []
        if not rows:
            st.info("No appointments match.")
        else:
            df = pd.DataFrame(rows)
            df["start"] = pd.to_datetime(df["start"].str.slice(0, 16))
            view = df[["ref", "start", "service", "provider", "caller_name", "caller_phone", "status", "source",
                       "confirmed", "calendar_sync"]].rename(columns={
                "ref": "Ref", "start": "When", "service": "Service", "provider": "With", "caller_name": "Name",
                "caller_phone": "Phone", "status": "Status", "source": "Booked via", "confirmed": "Confirmed by text",
                "calendar_sync": "Calendar"})
            view["Status"] = view["Status"].map(lambda s: STATUS_LABELS.get(s, s))
            picked = st.dataframe(view, hide_index=True, width="stretch", on_select="rerun",
                                  selection_mode="single-row",
                                  column_config={"When": st.column_config.DatetimeColumn(format="ddd D MMM, HH:mm")})
            sel = picked.selection.rows if picked and picked.selection else []
            if not sel:
                st.caption("Select a row to change it.")
            else:
                appt = rows[sel[0]]
                st.markdown(f"**{appt['service']}** for **{appt['caller_name']}** on "
                            f"{appt['start'][:16].replace('T', ' at ')} ({STATUS_LABELS.get(appt['status'])})")
                if appt.get("notes"):
                    st.caption(f"Notes: {appt['notes']}")
                started = pd.Timestamp(appt["start"]) <= pd.Timestamp.now(tz="UTC")
                if appt["status"] == "booked" and not started:
                    move, cancel = st.columns(2)
                    with move.popover("Move", width="stretch"):
                        new = _slot_picker(a, tid, appt["service"], None, f"mv{appt['id']}")
                        if new and st.button("Move to this slot", key=f"mvgo{appt['id']}", type="primary"):
                            if tool_result(call(lambda: a.post(a.t(tid, f"/appointments/{appt['id']}/reschedule"),
                                                               {"new_start": new}))):
                                st.rerun()
                    with cancel.popover("Cancel", width="stretch"):
                        st.write("The customer gets a text (and an email if we have one).")
                        if st.button("Cancel appointment", key=f"cx{appt['id']}", type="primary"):
                            if tool_result(call(lambda: a.post(a.t(tid, f"/appointments/{appt['id']}/cancel")))):
                                st.rerun()
                elif appt["status"] in ("booked", "completed", "no_show") and started:
                    done, noshow = st.columns(2)
                    if done.button("Mark completed", width="stretch", disabled=appt["status"] == "completed"):
                        if call(lambda: a.post(a.t(tid, f"/appointments/{appt['id']}/status"), {"status": "completed"}),
                                success="Marked completed."):
                            st.rerun()
                    if noshow.button("Mark no-show", width="stretch", disabled=appt["status"] == "no_show"):
                        if call(lambda: a.post(a.t(tid, f"/appointments/{appt['id']}/status"), {"status": "no_show"}),
                                success="Marked no-show."):
                            st.rerun()

    with tab_new:
        st.caption("Staff bookings use the same rules and conflict checks as the assistant, and may book at short "
                   "notice or outside online hours. The customer gets a confirmation text.")
        services, providers = _services(cfg), _providers(cfg)
        if not services:
            st.warning("This business has no active services.")
            return
        c1, c2 = st.columns(2)
        service = c1.selectbox("Service", services, key="new_service")
        provider = c2.selectbox("With", ["Anyone"] + providers, key="new_provider") if len(providers) > 1 else "Anyone"
        start = _slot_picker(a, tid, service, None if provider == "Anyone" else provider, "new")
        with st.form("new_booking"):
            n1, n2 = st.columns(2)
            name = n1.text_input("Customer name")
            phone = n2.text_input("Phone")
            e1, e2 = st.columns(2)
            email = e1.text_input("Email (optional)")
            notes = e2.text_input("Notes (optional)")
            if st.form_submit_button("Book", type="primary", disabled=start is None):
                body = {"service": service, "start": start, "caller_name": name, "caller_phone": phone,
                        "email": email or None, "notes": notes or None,
                        "provider": None if provider == "Anyone" else provider}
                tool_result(call(lambda: a.post(a.t(tid, "/appointments"), body)))
