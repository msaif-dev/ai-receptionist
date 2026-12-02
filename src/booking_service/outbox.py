"""Outbox: queue notifications and calendar syncs inside the booking transaction, send after commit.

Every message has a unique `dedupe_key`, so a retried tool call or a re-run of the worker
never sends a second SMS (NFR-08). Calendar writes reuse the appointment id as the event id.
"""

from __future__ import annotations

import datetime as dt
import logging
import threading

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from booking_service import models as m
from booking_service.adapters import calendar as cal
from booking_service.adapters import messaging
from booking_service.db import session_scope
from booking_service.settings import get_settings
from booking_service.templates import render
from booking_service.tenant_config import get_config
from booking_service.timeutil import now_utc

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 5


def enqueue(
    session: Session,
    *,
    tenant_id: str,
    channel: str,
    template: str,
    to: str,
    dedupe_key: str,
    values: dict,
    caller: m.Caller | None = None,
    appointment_id: str | None = None,
) -> m.Message | None:
    """Queue a templated message. Returns None if skipped (duplicate, opted out or over the cap)."""
    if session.scalar(select(m.Message.id).where(m.Message.dedupe_key == dedupe_key)):
        return None
    subject, body = render(template, **values)
    status = "queued"
    error = None
    if channel in ("sms", "whatsapp"):
        if caller is not None and caller.opted_out and template not in ("sms_opt_out_ack",):
            status, error = "skipped", "opted out"
        else:
            since = now_utc() - dt.timedelta(days=1)
            sent_today = session.scalar(select(func.count(m.Message.id)).where(
                m.Message.tenant_id == tenant_id, m.Message.to_address == to,
                m.Message.channel == channel, m.Message.created_at >= since)) or 0
            if sent_today >= get_settings().sms_daily_cap_per_number:
                status, error = "skipped", "daily cap reached"
    msg = m.Message(tenant_id=tenant_id, caller_id=caller.id if caller else None, appointment_id=appointment_id,
                    channel=channel, template=template, to_address=to, subject=subject, body=body,
                    status=status, dedupe_key=dedupe_key, last_error=error)
    try:
        with session.begin_nested():
            session.add(msg)
    except IntegrityError:
        return None
    return msg if status == "queued" else None


# --------------------------------------------------------------------------------------
# Worker
# --------------------------------------------------------------------------------------

_event = threading.Event()
_worker: threading.Thread | None = None
_stop = threading.Event()


def kick() -> None:
    """Wake the worker (called right after a booking commits)."""
    _event.set()


def start_worker() -> None:
    global _worker
    if _worker and _worker.is_alive():
        return
    _stop.clear()
    _worker = threading.Thread(target=_loop, name="outbox", daemon=True)
    _worker.start()


def stop_worker() -> None:
    _stop.set()
    _event.set()


def _loop() -> None:
    while not _stop.is_set():
        _event.wait(timeout=10)
        _event.clear()
        try:
            drain()
        except Exception:  # pragma: no cover - keep the worker alive
            log.exception("outbox drain failed")


def drain(limit: int = 100) -> int:
    """Process pending calendar syncs and queued messages. Returns items processed."""
    return sync_calendars(limit) + send_messages(limit)


def send_messages(limit: int = 100) -> int:
    with session_scope() as s:
        ids = list(s.scalars(select(m.Message.id).where(m.Message.status.in_(["queued", "retry"]))
                             .order_by(m.Message.id).limit(limit)))
    done = 0
    for mid in ids:
        with session_scope() as s:
            msg = s.get(m.Message, mid, with_for_update=not get_settings().is_sqlite)
            if msg is None or msg.status not in ("queued", "retry"):
                continue
            cfg = get_config(s, msg.tenant_id)
            from_ = cfg.sms_from if cfg and msg.channel == "sms" else None
            if cfg and msg.channel == "whatsapp":
                from_ = cfg.channels.whatsapp_number
            msg.attempts += 1
            try:
                res = messaging.get_sender(msg.channel).send(msg.to_address, msg.body, msg.subject, from_)
                msg.status, msg.provider_message_id, msg.sent_at = res.status, res.provider_id, now_utc()
                msg.last_error = None
            except Exception as exc:
                msg.last_error = str(exc)[:500]
                msg.status = "failed" if msg.attempts >= MAX_ATTEMPTS else "retry"
                log.warning("message %s failed (attempt %s): %s", msg.id, msg.attempts, exc)
            done += 1
    return done


def _event_for(a: m.Appointment, tz: str, business: str) -> cal.EventData:
    return cal.EventData(
        summary=f"{a.service.name} - {a.caller.name or 'Caller'}",
        description=f"Booked by AI receptionist ({a.source}). Phone: {a.caller.phone}. Ref {a.id[:8]}."
                    + (f"\nNotes: {a.notes}" if a.notes else ""),
        start=a.start_utc, end=a.end_utc, timezone=tz,
    )


def sync_calendars(limit: int = 100) -> int:
    with session_scope() as s:
        ids = list(s.scalars(select(m.Appointment.id).where(
            m.Appointment.calendar_sync.in_(["pending", "delete_pending", "retry", "delete_retry"]))
            .limit(limit)))
    done = 0
    for aid in ids:
        with session_scope() as s:
            a = s.get(m.Appointment, aid, with_for_update=not get_settings().is_sqlite)
            if a is None or a.calendar_sync not in ("pending", "delete_pending", "retry", "delete_retry"):
                continue
            cfg = get_config(s, a.tenant_id)
            if cfg is None:
                continue
            if cfg.calendar.provider == "none":
                a.calendar_sync = "not_required"
                continue
            adapter = cal.get_adapter(cfg.calendar.provider)
            calendar_id = a.provider.calendar_id or cfg.calendar.calendar_id
            if not calendar_id:
                a.calendar_sync = "not_required"
                continue
            try:
                if a.calendar_sync in ("pending", "retry"):
                    if a.status == m.AppointmentStatus.BOOKED:
                        a.calendar_event_id = adapter.create_event(calendar_id, _event_for(a, cfg.timezone, cfg.name), a.id)
                        a.calendar_sync = "synced"
                    else:
                        a.calendar_sync = "not_required"
                else:
                    if a.calendar_event_id:
                        adapter.delete_event(calendar_id, a.calendar_event_id)
                    a.calendar_sync = "deleted"
                cal.busy_cache.clear()
            except Exception as exc:
                log.warning("calendar sync for appointment %s failed: %s", a.id, exc)
                a.calendar_sync = "retry" if a.calendar_sync in ("pending", "retry") else "delete_retry"
            done += 1
    return done
