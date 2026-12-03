"""Shared UI helpers: session, business picker, error handling, formatting."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

import streamlit as st

from ui.lib.api import Api, ApiError

T = TypeVar("T")


def api() -> Api | None:
    return st.session_state.get("api")


def require_api() -> Api:
    a = api()
    if a is None:
        st.info("Sign in from the sidebar to see this page.")
        st.stop()
    assert a is not None
    return a


def tenants() -> list[dict[str, Any]]:
    return st.session_state.get("tenants", [])


def pick_tenant(label: str = "Business") -> str:
    """The business being managed, shared across pages."""
    ts = tenants()
    if not ts:
        st.warning("No businesses available for this account.")
        st.stop()
    ids = [t["id"] for t in ts]
    names = {t["id"]: f"{t['name']} ({t['id']})" for t in ts}
    current = st.session_state.get("tenant_id")
    index = ids.index(current) if current in ids else 0
    if len(ids) == 1:
        st.session_state["tenant_id"] = ids[0]
        return ids[0]
    chosen = st.sidebar.selectbox(label, ids, index=index, format_func=lambda i: names[i], key="tenant_picker")
    st.session_state["tenant_id"] = chosen
    return str(chosen)


def call(fn: Callable[[], T], success: str | None = None) -> T | None:
    """Run an API call; show the backend's message instead of a stack trace on failure."""
    try:
        out = fn()
    except ApiError as exc:
        st.error(_detail(exc.detail))
        return None
    except Exception as exc:  # network down etc.
        st.error(f"Could not reach the booking service: {exc}")
        return None
    if success:
        st.success(success)
    return out


def _detail(detail: Any) -> str:
    if isinstance(detail, list):
        return "; ".join(f"{'.'.join(str(p) for p in d.get('loc', []))}: {d.get('msg')}" for d in detail)
    return str(detail)


def tool_result(res: dict[str, Any] | None, ok: str | None = None) -> bool:
    """Show a booking-tool result. Returns True when it succeeded."""
    if res is None:
        return False
    if res.get("status") == "ok":
        st.success(ok or res.get("message", "Done."))
        return True
    st.error(res.get("message") or res.get("status"))
    for alt in res.get("alternatives") or []:
        st.caption(f"Free nearby: {alt['spoken']} ({alt['start']})")
    return False


def pct(v: float | None) -> str:
    return "–" if v is None else f"{v * 100:.0f}%"
