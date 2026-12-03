"""Background jobs: reminders (FR-26), outbound calls (FR-28), retention purge (NFR-13),
alerts (NFR-16), outbox retries."""

from __future__ import annotations

import datetime as dt
import logging
import threading

from sqlalchemy import exists, or_, select, update

from booking_service import alerts, outbound, outbox
from booking_service import models as m
from booking_service.adapters import voice as voice_platform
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
                if not a.caller.phone_verified:
                    continue  # never text a number nobody has proven they own (NFR-12)
                remaining = a.start_utc - now
                for i, h in enumerate(thresholds):
                    lower = dt.timedelta(hours=thresholds[i + 1]) if i + 1 < len(thresholds) else dt.timedelta(0)
                    if not (lower < remaining <= dt.timedelta(hours=h)):
                        continue
                    if a.created_at > a.start_utc - dt.timedelta(hours=h):
                        continue  # booked inside this window: no reminder needed
                    multi = len([p for p in cfg.providers if p.active]) > 1
                    lang = a.caller.language or "en"
                    msg = outbox.enqueue(
                        s, tenant_id=t.id, channel="sms", template="sms_reminder", to=a.caller.phone,
                        dedupe_key=f"reminder:{a.id}:{h}", caller=a.caller, appointment_id=a.id, lang=lang,
                        values={"business": cfg.name, "service": a.service.name,
                                "when": speak(a.start_utc, cfg.tz, lang),
                                "with_provider": f" ({a.provider.name})" if multi else ""})
                    queued += 1 if msg else 0
    return queued


def complete_past() -> int:
    """Mark finished appointments completed (staff can still change one to no_show)."""
    cutoff = now_utc() - dt.timedelta(hours=6)
    with session_scope() as s:
        res = s.execute(update(m.Appointment).where(
            m.Appointment.status == m.AppointmentStatus.BOOKED, m.Appointment.end_utc < cutoff,
        ).values(status=m.AppointmentStatus.COMPLETED))
        return int(getattr(res, "rowcount", 0) or 0)


def purge_expired() -> int:
    """Delete personal data past each tenant's retention period (NFR-13).

    * transcripts, summaries and recording links of old calls, and the recordings stored at the
      voice platform;
    * bodies of old messages and taken messages, tool-call arguments, appointment notes;
    * name, number and email of callers with no activity inside the period and nothing booked.
    Appointment rows themselves (service, time, status) stay as the business record.
    """
    purged = 0
    platform = voice_platform.get_platform()
    for tid in _tenant_ids():
        with session_scope() as s:
            cfg = get_config(s, tid)
            days = cfg.retention_days if cfg else 90
            cutoff = now_utc() - dt.timedelta(days=days)
            old_recorded = list(s.scalars(select(m.Call.id).where(
                m.Call.tenant_id == tid, m.Call.started_at < cutoff, m.Call.recording_url.is_not(None),
                m.Call.channel == "voice")))
            results = [
                s.execute(update(m.Call).where(m.Call.tenant_id == tid, m.Call.started_at < cutoff,
                                               or_(m.Call.transcript.is_not(None), m.Call.recording_url.is_not(None),
                                                   m.Call.summary.is_not(None)))
                          .values(transcript=None, recording_url=None, summary=None)),
                s.execute(update(m.Message).where(m.Message.tenant_id == tid, m.Message.created_at < cutoff,
                                                  m.Message.body != "[purged]").values(body="[purged]")),
                s.execute(update(m.BusinessMessage).where(m.BusinessMessage.tenant_id == tid,
                                                          m.BusinessMessage.created_at < cutoff,
                                                          m.BusinessMessage.body != "[purged]").values(body="[purged]")),
                s.execute(update(m.ToolInvocation).where(m.ToolInvocation.tenant_id == tid,
                                                         m.ToolInvocation.created_at < cutoff).values(args={})),
                s.execute(update(m.Appointment).where(m.Appointment.tenant_id == tid, m.Appointment.end_utc < cutoff,
                                                      m.Appointment.notes.is_not(None)).values(notes=None)),
            ]
            purged += sum(int(getattr(r, "rowcount", 0) or 0) for r in results)
            recent_appt = exists().where(m.Appointment.caller_id == m.Caller.id,
                                         or_(m.Appointment.end_utc >= cutoff,
                                             m.Appointment.status == m.AppointmentStatus.BOOKED))
            recent_call = exists().where(m.Call.caller_id == m.Caller.id, m.Call.started_at >= cutoff)
            stale = list(s.scalars(select(m.Caller).where(
                m.Caller.tenant_id == tid, m.Caller.updated_at < cutoff, m.Caller.name.is_not(None) | ~m.Caller.phone.like("purged-%"),
                ~recent_appt, ~recent_call)))
            for c in stale:
                if c.phone.startswith("purged-"):
                    continue
                c.name, c.email, c.phone, c.opted_out = None, None, f"purged-{c.id}"[:20], True
                purged += 1
            s.execute(update(m.WaitlistEntry).where(m.WaitlistEntry.tenant_id == tid,
                                                    m.WaitlistEntry.status == "waiting",
                                                    m.WaitlistEntry.date_to < now_utc().date())
                      .values(status="expired"))
        for call_id in old_recorded:
            try:
                platform.delete_call_data(call_id)
            except Exception as exc:
                log.warning("could not delete voice platform data for %s: %s", call_id, exc)
    return purged


def _tenant_ids() -> list[str]:
    with session_scope() as s:
        return list(s.scalars(select(m.Tenant.id)))


def run_once() -> dict[str, int]:
    out: dict[str, int] = {}
    for name, fn in (("reminders", send_reminders), ("completed", complete_past), ("purged", purge_expired),
                     ("outbound_calls", outbound.run), ("outbox", outbox.drain),
                     ("alerts", lambda: len(alerts.check_all()))):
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
