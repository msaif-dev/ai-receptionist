"""Customer chat: talk to a business's AI assistant, as a visitor to its website would."""

from __future__ import annotations

import uuid

import streamlit as st

from ui.lib import api as api_mod
from ui.lib.api import ApiError
from ui.lib.common import tenants

DEMO_TENANTS = ["demo-dental", "demo-plumbing"]


def _business_ids() -> list[str]:
    signed_in = [t["id"] for t in tenants()]
    return signed_in or DEMO_TENANTS


def render() -> None:
    ids = _business_ids()
    query_tenant = st.query_params.get("business")
    default = ids.index(query_tenant) if query_tenant in ids else 0
    col_a, col_b = st.columns([3, 1], vertical_alignment="bottom")
    tenant_id = col_a.selectbox("Business", ids, index=default, key="chat_business")
    if col_b.button("New conversation", width="stretch"):
        st.session_state.pop(f"chat:{tenant_id}", None)
        st.session_state.pop(f"chat_sid:{tenant_id}", None)
    try:
        info = api_mod.public_info(tenant_id)
    except ApiError:
        st.error("Online chat isn't available for this business.")
        return
    except Exception as exc:
        st.error(f"Could not reach the booking service at {api_mod.BACKEND_URL}: {exc}")
        return

    st.title(info["name"])
    st.caption(f"Chat with {info['assistant_name']}, an AI assistant. It can book, move or cancel appointments "
               "and answer questions about the business. Don't share medical details here.")
    sid = st.session_state.setdefault(f"chat_sid:{tenant_id}", uuid.uuid4().hex)
    history: list[dict[str, str]] = st.session_state.setdefault(f"chat:{tenant_id}", [
        {"role": "assistant", "content": f"Hi! I'm {info['assistant_name']}, the AI assistant for {info['name']}. "
                                         "How can I help?"}])
    for msg in history:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])

    if prompt := st.chat_input("Type your message"):
        history.append({"role": "user", "content": prompt})
        with st.chat_message("user"):
            st.markdown(prompt)
        with st.chat_message("assistant"):
            with st.spinner("Thinking..."):
                try:
                    reply = api_mod.public_chat(tenant_id, sid, prompt)
                except ApiError as exc:
                    reply = str(exc.detail) if exc.status == 429 else "Sorry, something went wrong. Please try again."
                except Exception:
                    reply = "Sorry, I couldn't reach the booking service."
            st.markdown(reply)
        history.append({"role": "assistant", "content": reply})
