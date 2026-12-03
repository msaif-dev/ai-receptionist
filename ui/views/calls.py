"""Calls and chats: every conversation with its outcome, actions, transcript and cost."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from ui.lib.common import call, pick_tenant, require_api
from ui.views.overview import OUTCOME_NAMES


def render() -> None:
    a = require_api()
    tid = pick_tenant()
    st.title("Calls and chats")
    channel = st.segmented_control("Channel", ["All", "voice", "chat", "whatsapp"], default="All",
                                   format_func=lambda c: {"voice": "Phone", "chat": "Web chat",
                                                          "whatsapp": "WhatsApp"}.get(c, c))
    rows = call(lambda: a.get(a.t(tid, "/calls"), channel=None if channel in (None, "All") else channel,
                              limit=300)) or []
    if not rows:
        st.info("No conversations yet. Try the customer chat, or run scripts/simulate_call.py.")
        return
    df = pd.DataFrame(rows)
    df["started"] = pd.to_datetime(df["started"].str.slice(0, 16))
    df["outcome_label"] = df["outcome"].map(lambda o: OUTCOME_NAMES.get(o, o or "In progress"))
    view = df[["started", "channel", "direction", "caller_name", "caller_phone", "duration_s", "outcome_label",
               "cost"]].rename(columns={"started": "When", "channel": "Channel", "direction": "Direction",
                                        "caller_name": "Name", "caller_phone": "Phone", "duration_s": "Seconds",
                                        "outcome_label": "Outcome", "cost": "Cost ($)"})
    picked = st.dataframe(view, hide_index=True, width="stretch", on_select="rerun",
                          selection_mode="single-row",
                          column_config={"When": st.column_config.DatetimeColumn(format="ddd D MMM, HH:mm"),
                                         "Cost ($)": st.column_config.NumberColumn(format="%.3f")})
    sel = picked.selection.rows if picked and picked.selection else []
    if not sel:
        st.caption("Select a conversation to see what happened.")
        return
    d = call(lambda: a.get(a.t(tid, f"/calls/{rows[sel[0]]['id']}")))
    if d is None:
        return
    st.subheader(f"{d['channel'].title()} {d['direction']} · {d['started'][:16].replace('T', ' ')}")
    m = st.columns(4)
    m[0].metric("Outcome", OUTCOME_NAMES.get(d["outcome"], d["outcome"] or "In progress"))
    m[1].metric("Duration", f"{d['duration_s'] or 0}s")
    m[2].metric("Cost", "–" if d["cost"] is None else f"${d['cost']:.3f}")
    latency = (d.get("metrics") or {}).get("turn_latency_ms")
    m[3].metric("Avg response time", "–" if latency is None else f"{latency / 1000:.2f}s",
                help="Voice only: time from the caller finishing to the assistant starting to speak.")
    if d.get("emergency"):
        st.warning("Emergency wording was detected on this call and the emergency message was given.")
    if d.get("transfer_to"):
        st.caption(f"Transfer approved to {d['transfer_to']}.")
    if d.get("recording_url"):
        st.markdown(f"[Recording]({d['recording_url']})")
    if d.get("summary"):
        st.markdown(f"**Summary:** {d['summary']}")
    st.markdown("**What the assistant did**")
    if d["tools"]:
        st.dataframe(pd.DataFrame(d["tools"]).rename(columns={"at": "At", "tool": "Action", "status": "Status",
                                                              "result": "Result", "latency_ms": "ms",
                                                              "args": "Details (personal data masked)"}),
                     hide_index=True, width="stretch")
    else:
        st.caption("No actions.")
    st.markdown("**Transcript**")
    st.text(d.get("transcript") or "No transcript (or it has passed the retention period).")
