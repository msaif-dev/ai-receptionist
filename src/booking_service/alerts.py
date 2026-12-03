"""Operator alerts (NFR-16): error rate, failed fallbacks, minutes cap, failed messages."""

from __future__ import annotations

import datetime as dt
import logging

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from booking_service import models as m
from booking_service.adapters import messaging
from booking_service.adapters.http import request
from booking_service.calls import minutes_this_month
from booking_service.db import session_scope
from booking_service.settings import get_settings
from booking_service.templates import render
from booking_service.tenant_config import get_config
from booking_service.timeutil import now_utc

log = logging.getLogger(__name__)


def raise_alert(kind: str, dedupe_key: str, message: str, tenant_id: str | None = None) -> bool:
    """Record and deliver an alert once per dedupe key. Returns True if newly raised."""
    try:
        with session_scope() as s:
            s.add(m.Alert(kind=kind, dedupe_key=dedupe_key[:200], message=message, tenant_id=tenant_id))
    except IntegrityError:
        return False
    log.warning("ALERT %s: %s", kind, message)
    st = get_settings()
    if st.alert_email:
        try:
            subject, body = render("email_alert", kind=kind, message=message)
            messaging.get_sender("email").send(st.alert_email, body, subject)
        except Exception as exc:
            log.error("alert email failed: %s", exc)
    if st.alert_webhook_url:
        try:
            request("POST", st.alert_webhook_url, json={"text": f"[{kind}] {message}"}, retries=1)
        except Exception as exc:
            log.error("alert webhook failed: %s", exc)
    return True


def check_all() -> list[str]:
    st = get_settings()
    raised = []
    now = now_utc()
    window = now - dt.timedelta(minutes=st.alert_window_min)
    bucket = int(now.timestamp() // (st.alert_window_min * 60))
    with session_scope() as s:
        total = s.scalar(select(func.count(m.ToolInvocation.id)).where(m.ToolInvocation.created_at >= window)) or 0
        errors = s.scalar(select(func.count(m.ToolInvocation.id)).where(
            m.ToolInvocation.created_at >= window, m.ToolInvocation.status == "error")) or 0
        fallback_calls = list(s.scalars(select(m.Call).where(m.Call.started_at >= now - dt.timedelta(hours=1))))
        failed_msgs = list(s.scalars(select(m.Message).where(m.Message.status == "failed",
                                                              m.Message.created_at >= now - dt.timedelta(days=1))))
        tenants = [(t.id, t.minutes_cap) for t in s.scalars(select(m.Tenant).where(m.Tenant.status == "active"))]
        fallbacks = list(s.scalars(select(m.AuditLog).where(m.AuditLog.action == "fallback_forward",
                                                             m.AuditLog.at >= now - dt.timedelta(hours=1))))
    if total >= 5 and errors / total > st.alert_error_rate:
        if raise_alert("error_rate", f"error_rate:{bucket}",
                       f"{errors} of {total} tool calls failed in the last {st.alert_window_min} minutes."):
            raised.append("error_rate")
    for c in fallback_calls:
        reason = (c.ended_reason or "").lower()
        if "assistant-request" in reason or "pipeline-error" in reason or "server" in reason and "error" in reason:
            if raise_alert("failed_call", f"failed_call:{c.id}", f"Call {c.id} for {c.tenant_id} ended with {c.ended_reason}.",
                           c.tenant_id):
                raised.append("failed_call")
    for f in fallbacks:
        if raise_alert("fallback_used", f"fallback:{f.id}", f"Call forwarded to the business line for {f.tenant_id}: "
                       f"{f.payload.get('reason')}", f.tenant_id):
            raised.append("fallback_used")
    for msg in failed_msgs:
        if raise_alert("message_failed", f"msgfail:{msg.id}", f"{msg.channel} message {msg.id} ({msg.template}) for "
                       f"{msg.tenant_id} failed: {msg.last_error}", msg.tenant_id):
            raised.append("message_failed")
    month = now.strftime("%Y-%m")
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    for tid, cap in tenants:
        used = minutes_this_month(tid)
        if cap and used >= 0.8 * cap and raise_alert("minutes_80", f"minutes80:{tid}:{month}",
                                                     f"{tid} has used {used:.0f} of {cap} minutes this month.", tid):
            raised.append("minutes_80")
        if used >= 10:  # NFR-17: variable cost per minute against the tenant's target
            with session_scope() as s:
                cost = s.scalar(select(func.coalesce(func.sum(m.Call.cost), 0.0)).where(
                    m.Call.tenant_id == tid, m.Call.started_at >= month_start, m.Call.channel == "voice")) or 0.0
                cfg = get_config(s, tid)
            target = cfg.cost_per_minute_target if cfg else 0.15
            per_min = float(cost) / used
            if per_min > target and raise_alert("cost_per_minute", f"cpm:{tid}:{month}",
                                                f"{tid} costs ${per_min:.3f} per minute this month "
                                                f"(target ${target:.2f}).", tid):
                raised.append("cost_per_minute")
    return raised
