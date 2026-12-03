"""Messages taken for the team, and every text and email sent."""

from __future__ import annotations

from functools import partial

import pandas as pd
import streamlit as st

from ui.lib.common import call, pick_tenant, require_api

STATUS = {"sent": "Sent", "simulated": "Simulated (no SMS/email account set up)", "queued": "Queued",
          "retry": "Retrying", "failed": "Failed", "skipped": "Not sent (opted out or daily cap)",
          "unknown": "Unknown (check with the provider)"}


def render() -> None:
    a = require_api()
    tid = pick_tenant()
    st.title("Messages and texts")
    tab_msgs, tab_sent = st.tabs(["Messages for the team", "Texts and emails sent"])
    with tab_msgs:
        open_only = st.toggle("Only open messages", value=True)
        rows = call(lambda: a.get(a.t(tid, "/messages"), open_only=str(open_only).lower())) or []
        if not rows:
            st.info("Nothing waiting." if open_only else "No messages yet.")
        for msg in rows:
            with st.container(border=True):
                top = st.columns([3, 1])
                top[0].markdown(f"**{msg['caller_name']}** · {msg['caller_phone']} · {msg['at'][:16].replace('T', ' ')}")
                if msg["handled"]:
                    top[1].caption("Handled")
                elif top[1].button("Mark handled", key=f"h{msg['id']}", width="stretch"):
                    if call(partial(a.post, a.t(tid, f"/messages/{msg['id']}/handled"))):
                        st.rerun()
                st.write(msg["body"])
    with tab_sent:
        rows = call(lambda: a.get(a.t(tid, "/notifications"), limit=300)) or []
        if not rows:
            st.info("Nothing sent yet.")
        else:
            df = pd.DataFrame(rows)
            df["status"] = df["status"].map(lambda s: STATUS.get(s, s))
            st.dataframe(df[["at", "channel", "template", "to", "status", "body", "error"]].rename(columns={
                "at": "When", "channel": "Channel", "template": "Template", "to": "To", "status": "Status",
                "body": "Text", "error": "Error"}), hide_index=True, width="stretch")
