"""Outbound reminder and recall calls from fixed templates (FR-28).

* Reminder calls: `outbound.reminder_calls_hours_before` (e.g. [24]) per tenant.
* Recall campaigns: call people whose last visit for a service is older than N months and who
  have nothing booked for it.
* Rules: only within the tenant's calling hours and days, never to numbers that opted out of
  calls or messages, only to numbers proven to belong to the person, at most `max_attempts`
  tries, and the opening line is a tenant template filled with booking data, never model text.
"""

from __future__ import annotations

import datetime as dt
import logging
from string import Formatter
from typing import Any

from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from booking_service import calls
from booking_service import models as m
from booking_service.adapters import voice as voice_platform
from booking_service.db import session_scope
from booking_service.service import lookup_caller
from booking_service.templates import clean_name
from booking_service.tenant_config import WEEKDAYS, TenantConfig, get_config, parse_time
from booking_service.timeutil import local_to_utc, now_utc, speak

log = logging.getLogger(__name__)
RECALL_BATCH = 20


def fill(template: str, **values: Any) -> str:
    """Fill a tenant template; unknown placeholders become empty so a typo can't crash a call."""
    names = {f for _, f, _, _ in Formatter().parse(template) if f}
    return template.format(**{n: values.get(n, "") for n in names})


def in_calling_window(cfg: TenantConfig, when: dt.datetime) -> bool:
    local = when.astimezone(cfg.tz)
    if WEEKDAYS[local.weekday()] not in cfg.outbound.calling_days:
        return False
    for a, b in cfg.outbound.calling_hours:
        start = local_to_utc(local.date(), parse_time(a), cfg.tz)
        end = local_to_utc(local.date(), parse_time(b), cfg.tz)
        if start and end and start <= when < end:
            return True
    return False


def _add(s: Session, **kw: Any) -> bool:
    try:
        with s.begin_nested():
            s.add(m.OutboundCall(**kw))
        return True
    except IntegrityError:
        return False


def plan(tenant_id: str) -> int:
    """Create due reminder and recall call jobs for one tenant. Deduplicated by key."""
    now = now_utc()
    created = 0
    with session_scope() as s:
        cfg = get_config(s, tenant_id)
        if cfg is None or cfg.status != "active" or not cfg.outbound.enabled:
            return 0
        for h in cfg.outbound.reminder_calls_hours_before:
            appts = s.scalars(select(m.Appointment).where(
                m.Appointment.tenant_id == tenant_id, m.Appointment.status == m.AppointmentStatus.BOOKED,
                m.Appointment.start_utc > now, m.Appointment.start_utc <= now + dt.timedelta(hours=h),
                m.Appointment.created_at <= now - dt.timedelta(hours=1)))
            for a in appts:
                if a.caller.call_opted_out or a.caller.opted_out or not a.caller.phone_verified:
                    continue
                created += _add(s, tenant_id=tenant_id, caller_id=a.caller_id, appointment_id=a.id, kind="reminder",
                                dedupe_key=f"remcall:{a.id}:{h}", scheduled_for=now)
        for camp in cfg.outbound.recall_campaigns:
            if not camp.active:
                continue
            svc_cfg = cfg.service(camp.service)
            if svc_cfg is None:
                continue
            svc = s.scalar(select(m.Service).where(m.Service.tenant_id == tenant_id, m.Service.key == svc_cfg.id))
            if svc is None:
                continue
            due_before = now - dt.timedelta(days=30 * camp.months_since_last)
            last_visit = (select(m.Appointment.caller_id, func.max(m.Appointment.start_utc).label("last"))
                          .where(m.Appointment.tenant_id == tenant_id, m.Appointment.service_id == svc.id,
                                 m.Appointment.status.in_([m.AppointmentStatus.COMPLETED, m.AppointmentStatus.BOOKED]))
                          .group_by(m.Appointment.caller_id).subquery())
            rows = s.execute(select(m.Caller).join(last_visit, last_visit.c.caller_id == m.Caller.id).where(
                and_(last_visit.c.last < due_before, m.Caller.call_opted_out.is_(False), m.Caller.opted_out.is_(False),
                     m.Caller.phone_verified.is_(True))).limit(RECALL_BATCH)).scalars()
            month = now.strftime("%Y-%m")
            for caller in rows:
                created += _add(s, tenant_id=tenant_id, caller_id=caller.id, kind="recall", campaign_id=camp.id,
                                dedupe_key=f"recall:{camp.id}:{caller.id}:{month}", scheduled_for=now)
    return created


def place_due(tenant_id: str) -> int:
    """Place queued calls that are due, inside the calling window."""
    now = now_utc()
    placed = 0
    with session_scope() as s:
        cfg = get_config(s, tenant_id)
        if cfg is None or not cfg.outbound.enabled or not in_calling_window(cfg, now):
            return 0
        ids = list(s.scalars(select(m.OutboundCall.id).where(
            m.OutboundCall.tenant_id == tenant_id, m.OutboundCall.status == "queued",
            m.OutboundCall.scheduled_for <= now).order_by(m.OutboundCall.id).limit(10)))
    for oid in ids:
        placed += _place_one(oid)
    return placed


def _place_one(oid: int) -> int:
    now = now_utc()
    with session_scope() as s:
        oc = s.get(m.OutboundCall, oid)
        if oc is None or oc.status != "queued":
            return 0
        cfg = get_config(s, oc.tenant_id)
        caller = s.get(m.Caller, oc.caller_id)
        if cfg is None or caller is None:
            return 0
        if caller.call_opted_out or caller.opted_out:
            oc.status = "skipped"
            return 0
        appt = s.get(m.Appointment, oc.appointment_id) if oc.appointment_id else None
        if oc.kind == "reminder" and (appt is None or appt.status != m.AppointmentStatus.BOOKED or appt.start_utc <= now):
            oc.status = "skipped"
            return 0
        values = {"name": clean_name(caller.name or "").split(" ")[0] or "there", "assistant": cfg.assistant_name,
                  "business": cfg.name}
        if oc.kind == "reminder" and appt is not None:
            values |= {"service": appt.service.name, "when": speak(appt.start_utc, cfg.tz)}
            opening = fill(cfg.outbound.reminder_message, **values)
            detail = f"The appointment is {appt.service.name} on {speak(appt.start_utc, cfg.tz)} (id {appt.id})."
        else:
            camp = next((c for c in cfg.outbound.recall_campaigns if c.id == oc.campaign_id), None)
            if camp is None:
                oc.status = "skipped"
                return 0
            values |= {"service": camp.service}
            opening = fill(camp.message, **values)
            detail = f"The follow-up is for: {camp.service}."
        if cfg.recording_notice:
            opening = f"{opening} {cfg.recording_notice}"
        to, kind, tenant_id = caller.phone, oc.kind, cfg.id
        oc.attempts += 1
        oc.placed_at = now
    from booking_service.voice import build_assistant

    assistant = build_assistant(cfg, lookup_caller(tenant_id, to), purpose=kind, opening=opening,
                                purpose_detail=detail)
    try:
        if not cfg.outbound.phone_number_id and voice_platform.get_platform().name == "vapi":
            raise RuntimeError("outbound.phone_number_id is not set for this tenant")
        call_id, status = voice_platform.get_platform().place_call(
            cfg.outbound.phone_number_id or "", to, assistant, {"tenant_id": tenant_id, "outbound_call_id": oid})
    except Exception as exc:
        log.warning("outbound call %s failed: %s", oid, exc)
        with session_scope() as s:
            oc = s.get(m.OutboundCall, oid)
            assert oc is not None
            oc.last_error = str(exc)[:500]
            if oc.attempts >= cfg.outbound.max_attempts:
                oc.status = "failed"
            else:
                oc.scheduled_for = now + dt.timedelta(minutes=cfg.outbound.retry_after_minutes)
        return 0
    calls.start_call(tenant_id, call_id, to, "voice", direction="outbound", purpose=kind)
    with session_scope() as s:
        oc = s.get(m.OutboundCall, oid)
        assert oc is not None
        oc.provider_call_id, oc.status = call_id, status
    return 1


def run(tenant_ids: list[str] | None = None) -> int:
    with session_scope() as s:
        ids = tenant_ids or list(s.scalars(select(m.Tenant.id).where(m.Tenant.status == "active")))
    total = 0
    for tid in ids:
        plan(tid)
        total += place_due(tid)
    return total
