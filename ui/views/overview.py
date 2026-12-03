"""Business overview: headline numbers, daily activity, call outcomes, this month's usage."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from ui.lib import charts
from ui.lib.common import call, pct, pick_tenant, require_api

OUTCOME_NAMES = {
    "booked": "Booked", "rescheduled": "Rescheduled", "cancelled": "Cancelled", "answered": "Question answered",
    "message_taken": "Message taken", "transferred": "Transferred", "closed_offered_message": "After hours",
    "no_booking": "Checked, didn't book", "looked_up": "Looked up booking", "waitlisted": "Waiting list",
    "queue_joined": "Joined walk-in queue", "abandoned": "Hung up early", "dropped": "Dropped",
    "silent": "Silent", "system_error": "System error", "tool_failure": "Tool failure", "no_action": "No action",
    "opted_out": "Opted out of calls",
}


def render() -> None:
    a = require_api()
    tid = pick_tenant()
    days = st.sidebar.segmented_control("Period", [7, 30, 90], default=30, format_func=lambda d: f"{d} days",
                                        key="overview_days") or 30
    ov = call(lambda: a.get(a.t(tid, "/overview"), days=days))
    if ov is None:
        return
    t, s, u = ov["tenant"], ov["stats"], ov["usage"]
    st.title(t["name"])
    status = "Active" if t["status"] == "active" else "Paused: the assistant is forwarding calls"
    st.caption(f"{status} · {t['timezone']} · assistant {t['assistant_name']} · last {days} days")

    row1 = st.columns(4)
    row1[0].metric("Phone calls", s["calls"], border=True)
    row1[1].metric("Chats", s["chats"], border=True)
    row1[2].metric("Bookings made", s["bookings"], border=True)
    row1[3].metric("Booking completion", pct(s["booking_completion_rate"]), border=True,
                   help="Share of conversations where the caller wanted to book that ended in a booking (target 85%).")
    row2 = st.columns(4)
    row2[0].metric("Upcoming appointments", s["upcoming"], border=True)
    row2[1].metric("Cancellations", s["cancellations"], border=True)
    row2[2].metric("No-shows", s["no_shows"], border=True)
    row2[3].metric("Open messages", s["open_messages"], border=True,
                   help="Messages and callback requests taken for the team that nobody has marked handled.")

    series = call(lambda: a.get(a.t(tid, "/timeseries"), days=days))
    if series:
        df = pd.DataFrame(series)
        df["date"] = pd.to_datetime(df["date"])
        left, right = st.columns(2)
        with left:
            st.subheader("Conversations per day")
            st.altair_chart(charts.two_series_lines(df, "date", ["calls", "chats"], ["Phone calls", "Chats"],
                                                    "Conversations"), width="stretch")
        with right:
            st.subheader("Bookings and cancellations per day")
            st.altair_chart(charts.grouped_bars(df, "date", ["bookings", "cancellations"],
                                                ["Bookings", "Cancellations"], "Appointments"),
                            width="stretch")
        with st.expander("Show data"):
            st.dataframe(df.rename(columns=str.title), hide_index=True, width="stretch")

    calls_list = call(lambda: a.get(a.t(tid, "/calls"), limit=500)) or []
    if calls_list:
        st.subheader("How conversations ended")
        oc = pd.DataFrame(calls_list)
        oc = oc[oc["outcome"].notna()]
        if not oc.empty:
            counts = (oc["outcome"].map(lambda o: OUTCOME_NAMES.get(o, o)).value_counts()
                      .rename_axis("outcome").reset_index(name="conversations"))
            st.altair_chart(charts.ranked_bars(counts, "outcome", "conversations", "Conversations"),
                            width="stretch")
            missed = s["missed_call_texts"]
            st.caption(f"{missed} customer(s) whose call was missed or dropped got an automatic text back.")

    st.subheader("This month")
    cols = st.columns(4)
    cap = u["included_minutes"] or None
    cols[0].metric("Voice minutes", f"{u['voice_minutes']:.0f}", border=True,
                   help=f"Included in plan: {cap}" if cap else None)
    cols[1].metric("Texts sent", u["sms_sent"], border=True)
    cols[2].metric("Voice cost", f"${u['vendor_voice_cost']:.2f}", border=True)
    cpm = u["cost_per_minute"]
    cols[3].metric("Cost per minute", "–" if cpm is None else f"${cpm:.3f}", border=True,
                   delta=None if cpm is None else ("within target" if cpm <= u["cost_per_minute_target"]
                                                   else "over target"),
                   delta_color="normal" if cpm is None or cpm <= u["cost_per_minute_target"] else "inverse")
