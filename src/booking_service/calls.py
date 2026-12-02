"""Call records: start, end-of-call processing, summary to the business, missed-call text-back."""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

from sqlalchemy import func, select

from booking_service import models as m
from booking_service import outbox
from booking_service.db import session_scope
from booking_service.tenant_config import get_config, to_e164
from booking_service.timeutil import now_utc, speak

log = logging.getLogger(__name__)

# Tool result -> (intent, outcome) for summarising a call. Later entries win.
_OUTCOME_ORDER = [
    ("get_business_info", "ok", "question", "answered"),
    ("check_availability", "ok", "book", "no_booking"),
    ("find_appointments", "ok", "lookup", "looked_up"),
    ("join_waitlist", "ok", "book", "waitlisted"),
    ("take_message", "ok", "message", "message_taken"),
    ("transfer_to_human", "ok", "speak_to_person", "transferred"),
    ("transfer_to_human", "closed", "speak_to_person", "closed_offered_message"),
    ("cancel_appointment", "ok", "cancel", "cancelled"),
    ("reschedule_appointment", "ok", "reschedule", "rescheduled"),
    ("book_appointment", "ok", "book", "booked"),
]


def start_call(tenant_id: str, call_id: str, caller_phone: str | None, channel: str = "voice") -> None:
    with session_scope() as s:
        if s.get(m.Call, call_id) is not None:
            return
        caller = None
        if caller_phone:
            caller = s.scalar(select(m.Caller).where(m.Caller.tenant_id == tenant_id, m.Caller.phone == caller_phone))
        s.add(m.Call(id=call_id, tenant_id=tenant_id, caller_phone=caller_phone, channel=channel,
                     caller_id=caller.id if caller else None, started_at=now_utc()))


def call_phone(call_id: str) -> str | None:
    with session_scope() as s:
        c = s.get(m.Call, call_id)
        return c.caller_phone if c else None


def _parse_ts(v: Any) -> dt.datetime | None:
    if not v:
        return None
    try:
        if isinstance(v, int | float):
            return dt.datetime.fromtimestamp(v / 1000 if v > 1e12 else v, dt.UTC)
        return dt.datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(dt.UTC)
    except ValueError:
        return None


def classify(tenant_id: str, call_id: str, ended_reason: str | None, duration_s: int | None) -> tuple[str, str, list[str]]:
    with session_scope() as s:
        inv = list(s.scalars(select(m.ToolInvocation).where(
            m.ToolInvocation.tenant_id == tenant_id, m.ToolInvocation.call_id == call_id).order_by(m.ToolInvocation.id)))
    intent, outcome = "unknown", "no_action"
    actions = []
    for row in inv:
        actions.append(f"{row.tool}:{row.result_code}")
        for tool, code, i, o in _OUTCOME_ORDER:
            if row.tool == tool and row.result_code == code:
                if _OUTCOME_ORDER.index((tool, code, i, o)) >= _rank(outcome):
                    intent, outcome = i, o
    if any(r.status == "error" for r in inv) and outcome in ("no_action", "no_booking"):
        outcome = "tool_failure"
    reason = (ended_reason or "").lower()
    if "transfer" in reason or "forward" in reason:
        outcome = "transferred"
    if any(r.result_code == "emergency" or (r.tool == "transfer_to_human" and "emergency" in str(r.args)) for r in inv):
        intent = "emergency"
    if not inv and (duration_s or 0) < 20:
        outcome = "abandoned"
    if "error" in reason and outcome == "no_action":
        outcome = "system_error"
    return intent, outcome, actions


def _rank(outcome: str) -> int:
    for i, (_t, _c, _i, o) in enumerate(_OUTCOME_ORDER):
        if o == outcome:
            return i
    return -1


def end_call(tenant_id: str, msg: dict[str, Any]) -> m.Call:
    """Store an end-of-call report (Vapi format) and queue the summary / missed-call messages."""
    call = msg.get("call") or {}
    call_id = str(call.get("id") or msg.get("callId") or "")
    if not call_id:
        raise ValueError("end-of-call report without call id")
    artifact = msg.get("artifact") or {}
    analysis = msg.get("analysis") or {}
    customer = msg.get("customer") or call.get("customer") or {}
    started = _parse_ts(msg.get("startedAt") or call.get("startedAt"))
    ended = _parse_ts(msg.get("endedAt") or call.get("endedAt")) or now_utc()
    duration = msg.get("durationSeconds")
    if duration is None and started:
        duration = int((ended - started).total_seconds())
    ended_reason = msg.get("endedReason") or call.get("endedReason")
    raw_phone = customer.get("number")
    with session_scope() as s:
        cfg = get_config(s, tenant_id)
        assert cfg is not None
        phone = None
        if raw_phone:
            try:
                phone = to_e164(raw_phone, cfg.region)
            except ValueError:
                phone = None
        row = s.get(m.Call, call_id)
        if row is None:
            row = m.Call(id=call_id, tenant_id=tenant_id, channel="voice", started_at=started or ended)
            s.add(row)
        row.caller_phone = row.caller_phone or phone
        row.ended_at, row.duration_s = ended, int(duration or 0)
        row.transcript = artifact.get("transcript") or msg.get("transcript")
        row.recording_url = artifact.get("recordingUrl") or msg.get("recordingUrl")
        row.cost = msg.get("cost")
        row.ended_reason = ended_reason
        row.summary = analysis.get("summary") or msg.get("summary")
        if row.caller_phone and row.caller_id is None:
            caller = s.scalar(select(m.Caller).where(m.Caller.tenant_id == tenant_id, m.Caller.phone == row.caller_phone))
            row.caller_id = caller.id if caller else None
        s.flush()
    intent, outcome, actions = classify(tenant_id, call_id, ended_reason, int(duration or 0))
    with session_scope() as s:
        row = s.get(m.Call, call_id)
        assert row is not None
        row.intent, row.outcome = intent, outcome
        caller = s.get(m.Caller, row.caller_id) if row.caller_id else None
        cfg = get_config(s, tenant_id)
        assert cfg is not None
        if cfg.notification_email:
            outbox.enqueue(s, tenant_id=tenant_id, channel="email", template="email_call_summary",
                           to=cfg.notification_email, dedupe_key=f"summary:{call_id}", values={
                               "business": cfg.name, "caller": (caller.name if caller and caller.name else "Unknown caller"),
                               "caller_phone": row.caller_phone or "withheld", "when": speak(row.started_at, cfg.tz),
                               "duration": f"{row.duration_s or 0}s", "intent": intent, "outcome": outcome,
                               "actions": ", ".join(actions) or "none",
                               "summary": row.summary or "(no summary)", "recording": row.recording_url or "n/a"})
        if (cfg.missed_call_text_back and outcome in ("abandoned", "system_error", "tool_failure")
                and row.caller_phone and not (caller and caller.opted_out)):
            outbox.enqueue(s, tenant_id=tenant_id, channel="sms", template="sms_missed_call", to=row.caller_phone,
                           dedupe_key=f"missed:{call_id}", caller=caller, values={
                               "business": cfg.name, "phone": cfg.business_phone or cfg.phone_number or "",
                               "booking_link_text": f" or book at {cfg.booking_link}" if cfg.booking_link else ""})
    outbox.kick()
    with session_scope() as s:
        out = s.get(m.Call, call_id)
        assert out is not None
        return out


def minutes_this_month(tenant_id: str) -> float:
    now = now_utc()
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    with session_scope() as s:
        secs = s.scalar(select(func.coalesce(func.sum(m.Call.duration_s), 0)).where(
            m.Call.tenant_id == tenant_id, m.Call.started_at >= start, m.Call.channel == "voice")) or 0
    return float(secs) / 60.0
