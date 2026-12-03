"""Call and conversation records: start, outcome, end-of-call processing, summary to the business,
missed/dropped-call text-back (FR-27, FR-32, NFR-15)."""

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

# Tool result -> (intent, outcome). Later entries win.
_OUTCOME_ORDER = [
    ("get_business_info", "ok", "question", "answered"),
    ("queue_status", "ok", "queue", "answered"),
    ("check_availability", "ok", "book", "no_booking"),
    ("find_appointments", "ok", "lookup", "looked_up"),
    ("join_waitlist", "ok", "book", "waitlisted"),
    ("join_queue", "ok", "queue", "queue_joined"),
    ("opt_out_of_calls", "ok", "opt_out", "opted_out"),
    ("take_message", "ok", "message", "message_taken"),
    ("transfer_to_human", "closed", "speak_to_person", "closed_offered_message"),
    ("transfer_to_human", "ok", "speak_to_person", "transferred"),
    ("cancel_appointment", "ok", "cancel", "cancelled"),
    ("reschedule_appointment", "ok", "reschedule", "rescheduled"),
    ("book_appointment", "ok", "book", "booked"),
]
# Outcomes where the caller got what they came for: no text-back needed.
COMPLETED = {"answered", "looked_up", "waitlisted", "queue_joined", "opted_out", "message_taken", "transferred",
             "cancelled", "rescheduled", "booked", "closed_offered_message", "no_action"}
TEXT_BACK = {"abandoned": "sms_missed_call", "silent": "sms_dropped_call", "dropped": "sms_dropped_call",
             "system_error": "sms_dropped_call", "tool_failure": "sms_dropped_call"}


def start_call(tenant_id: str, call_id: str, caller_phone: str | None, channel: str = "voice",
               direction: str = "inbound", purpose: str | None = None) -> None:
    with session_scope() as s:
        if s.get(m.Call, call_id) is not None:
            return
        caller = None
        if caller_phone:
            caller = s.scalar(select(m.Caller).where(m.Caller.tenant_id == tenant_id, m.Caller.phone == caller_phone))
            if caller is not None and channel in ("voice", "whatsapp"):
                caller.phone_verified = True  # they called or messaged from it
        s.add(m.Call(id=call_id, tenant_id=tenant_id, caller_phone=caller_phone, channel=channel,
                     caller_id=caller.id if caller else None, started_at=now_utc(), direction=direction,
                     purpose=purpose))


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


def _rank(outcome: str) -> int:
    for i, (_t, _c, _i, o) in enumerate(_OUTCOME_ORDER):
        if o == outcome:
            return i
    return -1


def classify(tenant_id: str, call_id: str, ended_reason: str | None, duration_s: int | None,
             channel: str = "voice") -> tuple[str, str, list[str]]:
    with session_scope() as s:
        inv = list(s.scalars(select(m.ToolInvocation).where(
            m.ToolInvocation.tenant_id == tenant_id, m.ToolInvocation.call_id == call_id).order_by(m.ToolInvocation.id)))
    intent, outcome = "unknown", "no_action"
    actions = []
    for row in inv:
        actions.append(f"{row.tool}:{row.result_code}")
        for tool, code, i, o in _OUTCOME_ORDER:
            if row.tool == tool and row.result_code == code and _rank(o) >= _rank(outcome):
                intent, outcome = i, o
    if any(r.status == "error" for r in inv) and outcome in ("no_action", "no_booking"):
        outcome = "tool_failure"
    if any(r.tool == "emergency_guard" or (r.tool == "transfer_to_human" and "emergency" in str(r.args))
           for r in inv):
        intent = "emergency"
    if channel != "voice":
        return intent, outcome, actions
    reason = (ended_reason or "").lower()
    if "transfer" in reason or "forward" in reason:
        outcome = "transferred"
    if outcome not in COMPLETED or outcome == "no_action":
        if "error" in reason or "failed" in reason:
            outcome = "system_error"
        elif "silence" in reason:
            outcome = "silent"
        elif not inv and (duration_s or 0) < 20:
            outcome = "abandoned"
        elif outcome not in COMPLETED and ("customer-ended" in reason or "hangup" in reason or "hang-up" in reason
                                           or "disconnect" in reason):
            outcome = "dropped"
    return intent, outcome, actions


def refresh_outcome(tenant_id: str, call_id: str, channel: str, transcript: str | None = None) -> None:
    """Chat / WhatsApp: there is no end-of-call report, so update the record after every turn."""
    intent, outcome, _ = classify(tenant_id, call_id, None, None, channel)
    with session_scope() as s:
        row = s.get(m.Call, call_id)
        if row is None:
            return
        row.intent, row.outcome, row.ended_at = intent, outcome, now_utc()
        row.duration_s = int((row.ended_at - row.started_at).total_seconds())
        if transcript is not None:
            row.transcript = transcript[-20000:]


def _turn_latency_ms(metrics: dict[str, Any] | None) -> float | None:
    """Best-effort average turn latency from the voice platform's performance metrics (NFR-01)."""
    if not isinstance(metrics, dict):
        return None
    for key in ("turnLatencyAverage", "turn_latency_average", "averageTurnLatency"):
        if isinstance(metrics.get(key), int | float):
            return float(metrics[key])
    turns = metrics.get("turnLatencies")
    if isinstance(turns, list):
        raw = [t.get("turnLatency") if isinstance(t, dict) else t for t in turns]
        vals: list[float] = [float(v) for v in raw if isinstance(v, int | float)]
        if vals:
            return sum(vals) / len(vals)
    return None


def end_call(tenant_id: str, msg: dict[str, Any]) -> m.Call:
    """Store an end-of-call report (Vapi format) and queue the summary / text-back messages."""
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
        perf = artifact.get("performanceMetrics")
        if isinstance(perf, dict):
            row.metrics = {"performance": perf, "turn_latency_ms": _turn_latency_ms(perf)}
        if row.caller_phone and row.caller_id is None:
            caller = s.scalar(select(m.Caller).where(m.Caller.tenant_id == tenant_id, m.Caller.phone == row.caller_phone))
            row.caller_id = caller.id if caller else None
        direction = row.direction
        s.flush()
    intent, outcome, actions = classify(tenant_id, call_id, ended_reason, int(duration or 0))
    with session_scope() as s:
        row = s.get(m.Call, call_id)
        assert row is not None
        row.intent, row.outcome = intent, outcome
        caller = s.get(m.Caller, row.caller_id) if row.caller_id else None
        cfg = get_config(s, tenant_id)
        assert cfg is not None
        if direction == "outbound":
            _outbound_result(s, cfg, call_id, ended_reason, outcome)
        if cfg.notification_email:
            outbox.enqueue(s, tenant_id=tenant_id, channel="email", template="email_call_summary",
                           to=cfg.notification_email, dedupe_key=f"summary:{call_id}", values={
                               "business": cfg.name, "caller": (caller.name if caller and caller.name else "Unknown caller"),
                               "caller_phone": row.caller_phone or "withheld", "when": speak(row.started_at, cfg.tz),
                               "duration": f"{row.duration_s or 0}s", "intent": intent, "outcome": outcome,
                               "actions": ", ".join(actions) or "none",
                               "summary": row.summary or "(no summary)", "recording": row.recording_url or "n/a"})
        template = TEXT_BACK.get(outcome)
        if (direction == "inbound" and template and cfg.missed_call_text_back and row.caller_phone
                and not (caller and caller.opted_out)):
            lang = (caller.language if caller else None) or "en"
            outbox.enqueue(s, tenant_id=tenant_id, channel="sms", template=template, to=row.caller_phone,
                           dedupe_key=f"missed:{call_id}", caller=caller, lang=lang, values={
                               "business": cfg.name, "phone": cfg.business_phone or cfg.phone_number or "",
                               "booking_link_text": f" or book at {cfg.booking_link}" if cfg.booking_link else ""})
    outbox.kick()
    with session_scope() as s:
        out = s.get(m.Call, call_id)
        assert out is not None
        return out


def _outbound_result(s: Any, cfg: Any, call_id: str, ended_reason: str | None, outcome: str) -> None:
    oc = s.scalar(select(m.OutboundCall).where(m.OutboundCall.provider_call_id == call_id))
    if oc is None:
        return
    reason = (ended_reason or "").lower()
    if any(x in reason for x in ("no-answer", "did-not-answer", "busy", "voicemail", "failed")):
        if oc.attempts < cfg.outbound.max_attempts:
            oc.status = "queued"
            oc.scheduled_for = now_utc() + dt.timedelta(minutes=cfg.outbound.retry_after_minutes)
        else:
            oc.status = "no_answer"
    else:
        oc.status = "completed"
    oc.last_error = ended_reason


def minutes_this_month(tenant_id: str) -> float:
    now = now_utc()
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    with session_scope() as s:
        secs = s.scalar(select(func.coalesce(func.sum(m.Call.duration_s), 0)).where(
            m.Call.tenant_id == tenant_id, m.Call.started_at >= start, m.Call.channel == "voice")) or 0
    return float(secs) / 60.0
