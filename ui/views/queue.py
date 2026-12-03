"""Walk-in queue (FR-23) and the waiting list for appointments (FR-22)."""

from __future__ import annotations

from functools import partial

import pandas as pd
import streamlit as st

from ui.lib.common import call, pick_tenant, require_api


def render() -> None:
    a = require_api()
    tid = pick_tenant()
    st.title("Walk-ins and waiting list")
    cfg = call(lambda: a.get(a.t(tid, "/config"))) or {}
    tab_q, tab_w = st.tabs(["Walk-in queue", "Waiting list"])
    with tab_q:
        if not cfg.get("walk_in_queue", {}).get("enabled"):
            st.info("This business doesn't run a walk-in queue. The operator can turn it on in Settings "
                    "(walk_in_queue.enabled).")
        else:
            rows = call(lambda: a.get(a.t(tid, "/queue"))) or []
            avg = cfg["walk_in_queue"]["avg_minutes_per_customer"]
            st.metric("People waiting", len(rows), help=f"Wait estimate uses about {avg} minutes per person, or the "
                                                        "recent average when there is one.")
            for e in rows:
                with st.container(border=True):
                    cols = st.columns([3, 1, 1, 1])
                    cols[0].markdown(f"**{e['position']}. {e['name'] or 'Unknown'}** · {e['phone']} · joined "
                                     f"{e['joined'][11:16]}")
                    for col, status, label in ((cols[1], "served", "Served"), (cols[2], "left", "Left"),
                                               (cols[3], "no_show", "No-show")):
                        if col.button(label, key=f"q{e['id']}{status}", width="stretch"):
                            if call(partial(a.post, a.t(tid, f"/queue/{e['id']}"), {"status": status})):
                                st.rerun()
            with st.form("walk_in"):
                st.markdown("**Add a walk-in**")
                c1, c2 = st.columns(2)
                name, phone = c1.text_input("Name"), c2.text_input("Phone (they get a text when they're nearly up)")
                if st.form_submit_button("Add to queue"):
                    res = call(lambda: a.post(a.t(tid, "/queue"), {"caller_name": name, "caller_phone": phone}))
                    if res and res.get("status") == "ok":
                        st.success(res["message"])
                        st.rerun()
                    elif res:
                        st.error(res.get("message"))
    with tab_w:
        rows = call(lambda: a.get(a.t(tid, "/waitlist"))) or []
        if not rows:
            st.info("Nobody is on the waiting list. Callers are offered it when no slot suits them, and get a "
                    "text when a matching slot frees up.")
        else:
            st.dataframe(pd.DataFrame(rows).rename(columns=str.title), hide_index=True, width="stretch")
