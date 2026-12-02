"""Background jobs: reminders (FR-26), retention purge (NFR-13), alerts, outbox retries."""

from __future__ import annotations

import datetime as dt
import logging
import threading

from sqlalchemy import select, update

from booking_service import alerts, outbox
from booking_service import models as m
from booking_service.db import session_scope
from booking_service.settings import get_settings
from booking_service.tenant_config import get_config
from booking_service.timeutil import now_utc, speak

log = logging.getLogger(__name__)


def send_reminders() -> int:
    now = now_utc()
    queued = 0
    with session_scope() as s:
        tenants = list(s.scalars(select(m.Tenant).where(m.Tenant.status == "active")))
        for t in tenants:
            cfg = get_config(s, t.id)
            if cfg is None or not cfg.reminders_hours_before:
                continue
            thresholds = sorted(set(cfg.reminders_hours_before), reverse=True)
            horizon = now + dt.timedelta(hours=thresholds[0])
            appts = s.scalars(select(m.Appointment).where(
                m.Appointment.tenant_id == t.id, m.Appointment.status == m.AppointmentStatus.BOOKED,
                m.Appointment.start_utc > now, m.Appointment.start_utc <= horizon))
            for a in appts:
                remaining = a.start_utc - now
                for i, h in enumerate(thresholds):
                    lower = dt.timedelta(hours=thresholds[i + 1]) if i + 1 < len(thresholds) else dt.timedelta(0)
                    if not (lower < remaining <= dt.timedelta(hours=h)):
                        continue
                    if a.created_at > a.start_utc - dt.timedelta(hours=h):
                        continue  # booked inside this window: no reminder needed
                    multi = len([p for p in cfg.providers if p.active]) > 1
                    msg = outbox.enqueue(
                        s, tenant_id=t.id, channel="sms", template="sms_reminder", to=a.caller.phone,
                        dedupe_key=f"reminder:{a.id}:{h}", caller=a.caller, appointment_id=a.id,
                        values={"business": cfg.name, "service": a.service.name, "when": speak(a.start_utc, cfg.tz),
                                "with_provider": f" with {a.provider.name}" if multi else ""})
                    queued += 1 if msg else 0
    return queued


def complete_past() -> int:
    cutoff = now_utc() - dt.timedelta(hours=6)
    with session_scope() as s:
        res = s.execute(update(m.Appointment).where(
            m.Appointment.status == m.AppointmentStatus.BOOKED, m.Appointment.end_utc < cutoff,
        ).values(status=m.AppointmentStatus.COMPLETED))
        return res.rowcount or 0  # type: ignore[attr-defined]


def purge_expired() -> int:
    """Delete transcripts, recordings links and message bodies past each tenant's retention period."""
    purged = 0
    with session_scope() as s:
        for t in list(s.scalars(select(m.Tenant))):
            cfg = get_config(s, t.id)
            days = cfg.retention_days if cfg else 90
            cutoff = now_utc() - dt.timedelta(days=days)
            r1 = s.execute(update(m.Call).where(m.Call.tenant_id == t.id, m.Call.started_at < cutoff,
                                                m.Call.transcript.is_not(None))
                           .values(transcript=None, recording_url=None, summary=None))
            r2 = s.execute(update(m.Message).where(m.Message.tenant_id == t.id, m.Message.created_at < cutoff,
                                                   m.Message.body != "[purged]").values(body="[purged]"))
            r3 = s.execute(update(m.BusinessMessage).where(m.BusinessMessage.tenant_id == t.id,
                                                           m.BusinessMessage.created_at < cutoff,
                                                           m.BusinessMessage.body != "[purged]").values(body="[purged]"))
            r4 = s.execute(update(m.ToolInvocation).where(m.ToolInvocation.tenant_id == t.id,
                                                          m.ToolInvocation.created_at < cutoff).values(args={}))
            for r in (r1, r2, r3, r4):
                purged += int(getattr(r, "rowcount", 0) or 0)
            s.execute(update(m.WaitlistEntry).where(m.WaitlistEntry.tenant_id == t.id,
                                                    m.WaitlistEntry.status == "waiting",
                                                    m.WaitlistEntry.date_to < now_utc().date())
                      .values(status="expired"))
    return purged


def run_once() -> dict[str, int]:
    out: dict[str, int] = {}
    for name, fn in (("reminders", send_reminders), ("completed", complete_past), ("purged", purge_expired),
                     ("outbox", outbox.drain), ("alerts", lambda: len(alerts.check_all()))):
        try:
            out[name] = fn()
        except Exception:
            log.exception("scheduled job %s failed", name)
            out[name] = -1
    return out


_stop = threading.Event()
_thread: threading.Thread | None = None


def start() -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    interval = get_settings().scheduler_interval_s

    def loop() -> None:
        while not _stop.wait(interval):
            run_once()

    _thread = threading.Thread(target=loop, name="scheduler", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
