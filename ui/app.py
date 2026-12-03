"""AI Receptionist: Streamlit front end.

Run:  streamlit run ui/app.py     (BACKEND_URL defaults to http://localhost:8000)

* Customer chat is open to everyone (it is what a business would embed on its website).
* Sign in as `admin` with ADMIN_API_KEY for the operator pages, or as a business id with
  its owner password for that business's pages.
"""

from __future__ import annotations

import sys
from pathlib import Path

import streamlit as st

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # `streamlit run ui/app.py` from the repo root
    sys.path.insert(0, str(ROOT))

from ui.lib import api as api_mod  # noqa: E402
from ui.lib.api import Api, ApiError  # noqa: E402
from ui.views import (  # noqa: E402
    appointments,
    calls,
    chat,
    customers,
    inbox,
    operator,
    overview,
    queue,
    settings,
)

st.set_page_config(page_title="AI Receptionist", page_icon=":material/support_agent:", layout="wide")


def sign_in_box() -> None:
    with st.sidebar:
        if st.session_state.get("api") is None:
            with st.form("login", clear_on_submit=False):
                st.markdown("**Staff sign-in**")
                user = st.text_input("User", placeholder="admin, or your business id")
                password = st.text_input("Password", type="password")
                if st.form_submit_button("Sign in", width="stretch"):
                    try:
                        me = api_mod.login(user.strip(), password)
                    except ApiError as exc:
                        st.error("Wrong user or password." if exc.status == 401 else str(exc.detail))
                    except Exception as exc:
                        st.error(f"Could not reach the booking service at {api_mod.BACKEND_URL}: {exc}")
                    else:
                        st.session_state.update(api=Api(user.strip(), password), role=me["role"],
                                                tenants=me["tenants"], user=me["user"])
                        st.rerun()
            st.caption(f"Service: {api_mod.BACKEND_URL}")
        else:
            role = "Operator" if st.session_state.get("role") == "admin" else "Business owner"
            st.caption(f"Signed in as **{st.session_state.get('user')}** ({role})")
            if st.button("Sign out", width="stretch"):
                for k in ("api", "role", "tenants", "user", "tenant_id"):
                    st.session_state.pop(k, None)
                st.rerun()


def main() -> None:
    sign_in_box()
    signed_in = st.session_state.get("api") is not None
    pages: dict[str, list[st.Page]] = {
        "Customers": [st.Page(chat.render, title="Chat with the assistant", icon=":material/chat:",
                              url_path="chat", default=not signed_in)],
    }
    if signed_in:
        pages["Business"] = [
            st.Page(overview.render, title="Overview", icon=":material/monitoring:", url_path="overview", default=True),
            st.Page(appointments.render, title="Appointments", icon=":material/calendar_month:", url_path="appointments"),
            st.Page(calls.render, title="Calls and chats", icon=":material/call:", url_path="calls"),
            st.Page(inbox.render, title="Messages and texts", icon=":material/inbox:", url_path="inbox"),
            st.Page(queue.render, title="Walk-ins and waiting list", icon=":material/groups:", url_path="queue"),
            st.Page(customers.render, title="Customers", icon=":material/contacts:", url_path="customers"),
            st.Page(settings.render, title="Settings", icon=":material/settings:", url_path="settings"),
        ]
        if st.session_state.get("role") == "admin":
            pages["Operator"] = [
                st.Page(operator.render, title="All businesses", icon=":material/apartment:", url_path="operator"),
            ]
    st.navigation(pages).run()


main()
