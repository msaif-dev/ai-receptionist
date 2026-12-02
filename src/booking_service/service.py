"""Booking service: the tools voice and chat both call (section 5.4).

Rules, re-checks and idempotency live here in code, not in a prompt. `tenant_id` always
comes from the authenticated request (ToolContext), never from the model.

Every tool returns a dict with `status` ("ok" or a code such as "slot_taken") and a
`message` the agent can say more or less as-is.
"""

from __future__ import annotations

import datetime as dt
import functools
import hashlib
import inspect
import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from booking_service import models as m
from booking_service import outbox, rules
from booking_service.adapters import calendar as cal
from booking_service.db import session_scope
from booking_service.privacy import mask_dict
from booking_service.templates import clean_name, clean_text
from booking_service.tenant_config import ProviderCfg, ServiceCfg, TenantConfig, get_config, to_e164
from booking_service.timeutil import (
    TimeParseError,
    iso_local,
    now_utc,
    parse_date,
    parse_start,
    speak,
    today_local,
)

log = logging.getLogger(__name__)

TOOL_FAILURE_MESSAGE = (
    "I'm having trouble with the booking system right now. I can take a message so the team "
    "calls you back, or put you through to someone."
)


@dataclass
class ToolContext:
    """Who is asking. Filled in by the transport layer, never by the model."""

    tenant_id: str
    channel: str = "api"  # voice | chat | whatsapp | api
    session_id: str | None = None  # voice call id / chat thread id
    caller_phone: str | None = None  # verified number (voice caller ID, WhatsApp sender)
    request_id: str | None = None  # per-tool-call id from the platform, used for idempotency


class ToolError(Exception):
    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra

    def as_result(self) -> dict[str, Any]:
        return {"status": self.code, "message": self.message, **self.extra}


# --------------------------------------------------------------------------------------
# Tool wrapper: timing, error handling, audit trail (NFR-15)
# --------------------------------------------------------------------------------------

TOOLS: dict[str, Callable[..., dict[str, Any]]] = {}


def tool(name: str) -> Callable[[Callable[..., dict[str, Any]]], Callable[..., dict[str, Any]]]:
    def deco(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
        sig = inspect.signature(fn)
        params = set(sig.parameters) - {"ctx"}

        @functools.wraps(fn)
        def wrapper(ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
            t0 = time.perf_counter()
            status, code = "ok", "ok"
            # Ignore arguments the tool does not take (models sometimes add extras).
            kwargs = {k: v for k, v in kwargs.items() if k in params and v is not None}
            try:
                sig.bind(ctx, **kwargs)
            except TypeError as exc:
                kwargs_err: str | None = str(exc)
            else:
                kwargs_err = None
            try:
                if kwargs_err:
                    raise ToolError("invalid_arguments", f"Invalid arguments: {kwargs_err}")
                result = fn(ctx, **kwargs)
                code = str(result.get("status", "ok"))
            except ToolError as exc:
                result, status, code = exc.as_result(), "rejected", exc.code
            except Exception:
                log.exception("tool %s failed", name)
                result = {"status": "error", "message": TOOL_FAILURE_MESSAGE}
                status, code = "error", "error"
            latency = int((time.perf_counter() - t0) * 1000)
            try:
                with session_scope() as s:
                    s.add(m.ToolInvocation(tenant_id=ctx.tenant_id, call_id=ctx.session_id, tool=name,
                                           args=mask_dict(kwargs), status=status, result_code=code[:40],
                                           latency_ms=latency))
            except Exception:  # pragma: no cover - never fail the call because of the audit row
                log.exception("could not record tool invocation")
            return result

        TOOLS[name] = wrapper
        return wrapper

    return deco


def call_tool(ctx: ToolContext, name: str, args: dict[str, Any]) -> dict[str, Any]:
    fn = TOOLS.get(name)
    if fn is None:
        return {"status": "unknown_tool", "message": f"No tool called {name}."}
    return fn(ctx, **(args or {}))


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


def _cfg(s: Session, ctx: ToolContext) -> TenantConfig:
    cfg = get_config(s, ctx.tenant_id)
    if cfg is None:
        raise ToolError("unknown_tenant", "This business is not configured.")
    if cfg.status != "active":
        raise ToolError("tenant_paused", "Online booking is paused. Please call the business directly.")
    return cfg


def _service(cfg: TenantConfig, ref: str | None) -> ServiceCfg:
    names = ", ".join(s.name for s in cfg.services if s.active)
    if not ref:
        if len([s for s in cfg.services if s.active]) == 1:
            return next(s for s in cfg.services if s.active)
        raise ToolError("service_required", f"Which service? We offer: {names}.", services=names)
    svc = cfg.service(ref)
    if svc is None:
        raise ToolError("unknown_service", f"We don't offer '{clean_text(ref, 40)}'. We offer: {names}.",
                        services=names)
    return svc


def _providers(s: Session, cfg: TenantConfig, ref: str | None) -> list[tuple[ProviderCfg, m.Provider]]:
    rows = {p.key: p for p in s.scalars(select(m.Provider).where(
        m.Provider.tenant_id == cfg.id, m.Provider.active.is_(True)).order_by(m.Provider.id))}
    if ref:
        pc = cfg.provider(ref)
        if pc is None or pc.id not in rows:
            names = ", ".join(p.name for p in cfg.providers if p.active)
            raise ToolError("unknown_provider", f"I couldn't find '{clean_text(ref, 40)}'. Options: {names}.")
        return [(pc, rows[pc.id])]
    return [(pc, rows[pc.id]) for pc in cfg.providers if pc.active and pc.id in rows]


def _phone(cfg: TenantConfig, raw: str | None) -> str:
    if not raw:
        raise ToolError("phone_required", "I need a phone number for the booking.")
    try:
        return to_e164(raw, cfg.region)
    except ValueError as exc:
        raise ToolError("invalid_phone", "That phone number doesn't look right. Could you repeat it?") from exc


def _busy(s: Session, cfg: TenantConfig, provider: m.Provider, start: dt.datetime, end: dt.datetime,
          exclude_id: str | None = None, fresh: bool = False) -> list[rules.Interval]:
    q = select(m.Appointment).where(
        m.Appointment.tenant_id == cfg.id, m.Appointment.provider_id == provider.id,
        m.Appointment.status == m.AppointmentStatus.BOOKED,
        m.Appointment.start_utc < end, m.Appointment.block_end_utc > start)
    busy = [rules.Interval(a.start_utc, a.block_end_utc) for a in s.scalars(q) if a.id != exclude_id]
    calendar_id = provider.calendar_id or cfg.calendar.calendar_id
    if cfg.calendar.provider != "none" and calendar_id:
        excluded = None
        if exclude_id:
            old = s.get(m.Appointment, exclude_id)
            excluded = (old.start_utc, old.end_utc) if old else None
        try:
            for a, b in cal.busy_cache.get(cal.get_adapter(cfg.calendar.provider), calendar_id, start, end, fresh):
                if excluded and (a, b) == excluded:
                    continue
                busy.append(rules.Interval(a, b))
        except Exception as exc:  # DB stays the source of truth if the calendar is down
            log.warning("calendar busy lookup failed for %s: %s", cfg.id, exc)
    return busy


def _slot_dict(cfg: TenantConfig, slot: rules.Slot) -> dict[str, str]:
    pname = next((p.name for p in cfg.providers if p.id == slot.provider_key), slot.provider_key)
    d = {"start": iso_local(slot.start, cfg.tz), "spoken": speak(slot.start, cfg.tz)}
    if len([p for p in cfg.providers if p.active]) > 1:
        d["provider"] = pname
    return d


def _alternatives(s: Session, cfg: TenantConfig, svc: ServiceCfg, around: dt.datetime,
                  provider_ref: str | None = None, n: int = 3, exclude_id: str | None = None) -> list[dict[str, str]]:
    """The n slots nearest to `around` within a week either side (FR-12)."""
    now = now_utc()
    horizon = rules.horizon_end(cfg, now)
    centre = min(around.astimezone(cfg.tz).date(), horizon)  # beyond the horizon: offer the latest allowed days
    start_day = max(centre - dt.timedelta(days=3), today_local(cfg.tz))
    days = [d for d in (start_day + dt.timedelta(days=i) for i in range(10)) if d <= horizon]
    if not days:
        return []
    window_s = rules.local_to_utc(days[0], dt.time(0), cfg.tz) or now
    window_e = (rules.local_to_utc(days[-1] + dt.timedelta(days=1), dt.time(0), cfg.tz)
                or now + dt.timedelta(days=11))
    provs = _providers(s, cfg, provider_ref)
    busy = {pc.id: _busy(s, cfg, row, window_s, window_e, exclude_id) for pc, row in provs}
    slots = rules.find_slots(cfg, svc, days, busy, now, preferred=None, limit=10_000)
    slots.sort(key=lambda sl: abs((sl.start - around).total_seconds()))
    return [_slot_dict(cfg, sl) for sl in sorted(slots[:n], key=lambda sl: sl.start)]


def _idem_key(ctx: ToolContext, tool_name: str, payload: dict[str, Any]) -> str:
    """Same conversation + same arguments = same booking (NFR-08).

    Keyed on the call/chat session, so a model that repeats a booking (or a platform that
    retries the webhook) gets the original result back. Plain API calls without a session use
    the Idempotency-Key header; with neither, every request is treated as new.
    """
    base = ctx.session_id or ctx.request_id or f"once-{uuid.uuid4()}"
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:24]
    return f"{ctx.tenant_id}:{base}:{tool_name}:{digest}"[:200]


def _lock_providers(s: Session, ids: list[int]) -> None:
    """Row-lock providers in id order. Serialises bookings per provider on Postgres and SQLite."""
    for pid in sorted(set(ids)):
        s.execute(update(m.Provider).where(m.Provider.id == pid).values(lock_version=m.Provider.lock_version + 1))


def _upsert_caller(s: Session, tenant_id: str, phone: str, name: str | None, email: str | None) -> m.Caller:
    caller = s.scalar(select(m.Caller).where(m.Caller.tenant_id == tenant_id, m.Caller.phone == phone))
    if caller is None:
        caller = m.Caller(tenant_id=tenant_id, phone=phone)
        s.add(caller)
    if name:
        caller.name = name
    if email:
        caller.email = email
    s.flush()
    return caller


def _confirmation_number(ctx: ToolContext, booked_phone: str) -> str:
    """Where the confirmation SMS goes. On voice/WhatsApp only the verified caller number (NFR-12)."""
    return ctx.caller_phone or booked_phone


def _msg_values(cfg: TenantConfig, a: m.Appointment) -> dict[str, Any]:
    multi = len([p for p in cfg.providers if p.active]) > 1
    return {
        "business": cfg.name, "service": a.service.name, "when": speak(a.start_utc, cfg.tz),
        "with_provider": f" with {a.provider.name}" if multi else "", "ref": a.id[:8].upper(),
        "phone": cfg.business_phone or cfg.phone_number or "", "name": a.caller.name or "",
        "address": cfg.address or "", "cutoff": cfg.rules.cancellation_cutoff_hours,
    }


def _appt_dict(cfg: TenantConfig, a: m.Appointment) -> dict[str, Any]:
    d = {"appointment_id": a.id, "ref": a.id[:8].upper(), "service": a.service.name,
         "start": iso_local(a.start_utc, cfg.tz), "spoken": speak(a.start_utc, cfg.tz)}
    if len([p for p in cfg.providers if p.active]) > 1:
        d["provider"] = a.provider.name
    return d


def _get_appt(s: Session, cfg: TenantConfig, ref: str) -> m.Appointment:
    ref = (ref or "").strip().lower()
    a = s.get(m.Appointment, ref) if len(ref) == 36 else None
    if a is None and len(ref) >= 8:
        matches = list(s.scalars(select(m.Appointment).where(
            m.Appointment.tenant_id == cfg.id, m.Appointment.id.like(f"{ref[:8]}%"))))
        a = matches[0] if len(matches) == 1 else None
    if a is None or a.tenant_id != cfg.id:
        raise ToolError("not_found", "I couldn't find that appointment. Let me look it up by phone number.")
    return a


# --------------------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------------------


@tool("get_business_info")
def get_business_info(ctx: ToolContext, topic: str = "") -> dict[str, Any]:
    with session_scope() as s:
        cfg = _cfg(s, ctx)
    t = (topic or "").lower()
    # Tenant FAQs first: an explicit keyword hit beats the generic topics below.
    words = {w.strip("?.,!") for w in t.split() if len(w) > 2}
    best, score = None, 0
    for f in cfg.faqs:
        keys = {k.lower() for k in f.keywords} | {w.strip("?.,!").lower() for w in f.question.split() if len(w) > 3}
        sc = len(words & keys) + sum(2 for k in f.keywords if k.lower() in t)
        if sc > score:
            best, score = f, sc
    if best is not None and score >= 2:
        return {"status": "ok", "answer": best.answer}
    if any(w in t for w in ("hour", "open", "close", "times")):
        answer = "Our opening hours are: " + rules.describe_hours(cfg) + "."
        upcoming = [h for h in cfg.holidays if 0 <= (h.date - today_local(cfg.tz)).days <= 30]
        if upcoming:
            answer += " We're closed on " + ", ".join(f"{h.date:%A %d %B} ({h.note})" for h in upcoming) + "."
        return {"status": "ok", "answer": answer}
    if any(w in t for w in ("address", "where", "location", "find you", "directions")) and cfg.address:
        return {"status": "ok", "answer": f"We're at {cfg.address}."}
    if any(w in t for w in ("service", "offer", "treatment", "do you do")):
        return {"status": "ok", "answer": "We offer: " + ", ".join(
            f"{s.name} ({s.duration_minutes} minutes)" for s in cfg.services if s.active) + "."}
    if any(w in t for w in ("price", "cost", "how much", "fee", "charge")):
        if not cfg.price_list_enabled:
            return {"status": "unknown", "message": "I can't give prices. Offer to take a message or transfer."}
        priced = [f"{s.name}: {s.price}" for s in cfg.services if s.active and s.price]
        return {"status": "ok", "answer": "Prices: " + "; ".join(priced) + "."} if priced else             {"status": "unknown", "message": "No price list is available. Offer to take a message."}
    if best is not None:
        return {"status": "ok", "answer": best.answer}
    return {"status": "unknown",
            "message": "I don't have that information. Say you don't know and offer to transfer or take a message."}


@tool("check_availability")
def check_availability(ctx: ToolContext, service: str | None = None, date: str | None = None,
                       date_from: str | None = None, date_to: str | None = None,
                       preferred_time: str | None = None, provider: str | None = None) -> dict[str, Any]:
    now = now_utc()
    with session_scope() as s:
        cfg = _cfg(s, ctx)
        svc = _service(cfg, service)
        today = today_local(cfg.tz)
        try:
            if date:
                days = [parse_date(date)]
            elif date_from:
                d0 = parse_date(date_from)
                d1 = parse_date(date_to) if date_to else d0 + dt.timedelta(days=6)
                if d1 < d0:
                    d0, d1 = d1, d0
                days = [d0 + dt.timedelta(days=i) for i in range(min((d1 - d0).days + 1, 14))]
            else:
                days = [today + dt.timedelta(days=i) for i in range(7)]
        except TimeParseError as exc:
            raise ToolError("invalid_date", str(exc)) from exc
        days = [d for d in days if d >= today]
        horizon = rules.horizon_end(cfg, now)
        if days and days[0] > horizon:
            raise ToolError("too_far_ahead", f"We only take bookings up to {cfg.rules.max_days_ahead} days ahead, "
                            f"so the latest date is {horizon:%A %d %B}.")
        if not days:
            raise ToolError("in_past", f"That date has passed. Today is {today:%A %d %B %Y}.")
        provs = _providers(s, cfg, provider)
        win_s = rules.local_to_utc(days[0], dt.time(0), cfg.tz) or now
        win_e = rules.local_to_utc(days[-1] + dt.timedelta(days=1), dt.time(0), cfg.tz) or now + dt.timedelta(days=15)
        busy = {pc.id: _busy(s, cfg, row, win_s, win_e) for pc, row in provs}
        slots = rules.find_slots(cfg, svc, days, busy, now, preferred_time, limit=5)
        result: dict[str, Any] = {"status": "ok", "service": svc.name, "duration_minutes": svc.duration_minutes,
                                  "timezone": cfg.timezone}
        notes = []
        for d in days[:1] if len(days) == 1 else []:
            note = rules.holiday_note(cfg, d)
            if note:
                notes.append(f"We're closed on {d:%A %d %B} ({note}).")
            elif not rules.day_intervals(cfg, d):
                notes.append(f"We're closed on {d:%A}s.")
        pref = rules.parse_preferred(preferred_time)
        if pref and pref[0] == "exact" and len(days) == 1:
            assert isinstance(pref[1], int)
            hh, mm = divmod(pref[1], 60)
            requested = rules.local_to_utc(days[0], dt.time(hh, mm), cfg.tz)
            available = requested is not None and any(sl.start == requested for sl in slots)
            result["requested_available"] = available
            if not available and requested is not None:
                alts = _alternatives(s, cfg, svc, requested, provider)
                result["slots"] = alts
                result["message"] = (f"{speak(requested, cfg.tz)} isn't available. "
                                     + (f"The nearest options are: {'; '.join(a['spoken'] for a in alts)}." if alts
                                        else "There's nothing close to that time."))
                if notes:
                    result["message"] = " ".join(notes) + " " + result["message"]
                return result
        if not slots and len(days) <= 7:
            # Look further ahead for the nearest alternatives.
            later = [days[-1] + dt.timedelta(days=i) for i in range(1, 15)]
            later = [d for d in later if d <= horizon]
            if later:
                w_s = rules.local_to_utc(later[0], dt.time(0), cfg.tz) or now
                w_e = rules.local_to_utc(later[-1] + dt.timedelta(days=1), dt.time(0), cfg.tz) or now
                busy2 = {pc.id: _busy(s, cfg, row, w_s, w_e) for pc, row in provs}
                slots = rules.find_slots(cfg, svc, later, busy2, now, preferred_time, limit=3)
                if slots:
                    notes.append("Nothing is free on the requested day(s); these are the next available.")
        result["slots"] = [_slot_dict(cfg, sl) for sl in slots]
        if not slots:
            result["status"] = "no_availability"
            result["message"] = " ".join(notes + ["No free slots found. Offer the waiting list or a different period."])
        else:
            result["message"] = " ".join(notes + ["Available: " + "; ".join(x["spoken"] for x in result["slots"]) + "."])
        return result


@tool("book_appointment")
def book_appointment(ctx: ToolContext, service: str | None = None, start: str = "", caller_name: str = "",
                     caller_phone: str | None = None, email: str | None = None, notes: str | None = None,
                     provider: str | None = None) -> dict[str, Any]:
    now = now_utc()
    with session_scope() as s:
        cfg = _cfg(s, ctx)
        svc = _service(cfg, service)
        try:
            start_utc = parse_start(start, cfg.tz)
        except TimeParseError as exc:
            raise ToolError("invalid_start", str(exc)) from exc
        name = clean_name(caller_name)
        if not name:
            raise ToolError("name_required", "I need the caller's name for the booking.")
        phone = _phone(cfg, caller_phone or ctx.caller_phone)
        email_clean = clean_text(email or "", 320) or None
        if email_clean and "@" not in email_clean:
            raise ToolError("invalid_email", "That email address doesn't look right.")
        key = _idem_key(ctx, "book", {"svc": svc.id, "start": start_utc.isoformat(), "phone": phone,
                                      "provider": provider or ""})
        existing = s.scalar(select(m.Appointment).where(m.Appointment.idempotency_key == key))
        if existing is not None:
            return {"status": "ok", "replayed": True, **_appt_dict(cfg, existing),
                    "message": f"Booked: {existing.service.name} on {speak(existing.start_utc, cfg.tz)}."}

        why = rules.violation(cfg, svc, start_utc, now)
        if why is not None:
            alts = _alternatives(s, cfg, svc, start_utc, provider)
            raise ToolError(why, _violation_message(cfg, why, start_utc), alternatives=alts)

        provs = _providers(s, cfg, provider)
        block = rules.block_for(svc, start_utc)
        chosen = None
        for _pc, row in provs:
            # Cheap check without a lock, then lock this provider only and re-check (FR-16).
            # Bookings for different providers therefore never wait for each other.
            if not rules.is_free(block, _busy(s, cfg, row, block.start, block.end)):
                continue
            _lock_providers(s, [row.id])
            if rules.is_free(block, _busy(s, cfg, row, block.start, block.end, fresh=True)):
                chosen = row
                break
        if chosen is None:
            s.rollback()
            alts = _alternatives(s, cfg, svc, start_utc, provider)
            raise ToolError("slot_taken", f"Sorry, {speak(start_utc, cfg.tz)} has just been taken. "
                            + (f"Nearest options: {'; '.join(a['spoken'] for a in alts)}." if alts else ""),
                            alternatives=alts)
        caller = _upsert_caller(s, cfg.id, phone, name, email_clean)
        svc_row = s.scalar(select(m.Service).where(m.Service.tenant_id == cfg.id, m.Service.key == svc.id))
        assert svc_row is not None
        appt = m.Appointment(
            tenant_id=cfg.id, caller=caller, service=svc_row, provider=chosen, start_utc=start_utc,
            end_utc=start_utc + dt.timedelta(minutes=svc.duration_minutes), block_end_utc=block.end,
            status=m.AppointmentStatus.BOOKED, idempotency_key=key, source=ctx.channel,
            notes=clean_text(notes or "", 500) or None, calendar_sync="pending")
        s.add(appt)
        try:
            s.flush()
        except IntegrityError as exc:  # exclusion constraint or idempotency race
            s.rollback()
            again = s.scalar(select(m.Appointment).where(m.Appointment.idempotency_key == key))
            if again is not None:
                return {"status": "ok", "replayed": True, **_appt_dict(cfg, again), "message": "Already booked."}
            alts = _alternatives(s, cfg, svc, start_utc, provider)
            raise ToolError("slot_taken", f"Sorry, {speak(start_utc, cfg.tz)} has just been taken.",
                            alternatives=alts) from exc
        values = _msg_values(cfg, appt)
        outbox.enqueue(s, tenant_id=cfg.id, channel="sms", template="sms_booked",
                       to=_confirmation_number(ctx, phone), dedupe_key=f"appt:{appt.id}:booked:sms",
                       values=values, caller=caller, appointment_id=appt.id)
        if email_clean:
            outbox.enqueue(s, tenant_id=cfg.id, channel="email", template="email_booked", to=email_clean,
                           dedupe_key=f"appt:{appt.id}:booked:email", values=values, caller=caller,
                           appointment_id=appt.id)
        _fulfil_waitlist(s, cfg.id, caller.id, svc_row.id)
        s.add(m.AuditLog(tenant_id=cfg.id, actor=f"{ctx.channel}:{ctx.session_id or '-'}",
                         action="appointment_booked", payload={"appointment_id": appt.id}))
        out = {"status": "ok", **_appt_dict(cfg, appt),
               "message": f"Booked: {svc.name} on {speak(start_utc, cfg.tz)}. A confirmation text is on its way."}
    outbox.kick()
    return out


def _violation_message(cfg: TenantConfig, why: str, start: dt.datetime) -> str:
    when = speak(start, cfg.tz)
    return {
        rules.IN_PAST: f"{when} has already passed.",
        rules.TOO_SOON: f"We need at least {cfg.rules.min_notice_minutes} minutes' notice, so {when} is too soon.",
        rules.TOO_FAR: f"We only book up to {cfg.rules.max_days_ahead} days ahead, so {when} is too far out.",
        rules.HOLIDAY: f"We're closed that day ({rules.holiday_note(cfg, start.astimezone(cfg.tz).date())}).",
        rules.OUTSIDE_HOURS: f"{when} is outside our opening hours.",
    }.get(why, f"{when} can't be booked.")


@tool("find_appointments")
def find_appointments(ctx: ToolContext, caller_phone: str | None = None, caller_name: str | None = None) -> dict[str, Any]:
    with session_scope() as s:
        cfg = _cfg(s, ctx)
        phone = _phone(cfg, caller_phone or ctx.caller_phone)
        caller = s.scalar(select(m.Caller).where(m.Caller.tenant_id == cfg.id, m.Caller.phone == phone))
        verified = ctx.caller_phone is not None and phone == ctx.caller_phone
        if caller is not None and not verified:
            # Looking up someone else's number: require the name on the booking to match.
            given = clean_name(caller_name or "").lower()
            stored = (caller.name or "").lower()
            if not given or not stored or (given.split()[0] != stored.split()[0]):
                raise ToolError("verification_required",
                                "For privacy, please give the name the appointment was booked under.")
        if caller is None:
            return {"status": "ok", "appointments": [], "message": "I can't find any upcoming appointments for that number."}
        appts = list(s.scalars(select(m.Appointment).where(
            m.Appointment.tenant_id == cfg.id, m.Appointment.caller_id == caller.id,
            m.Appointment.status == m.AppointmentStatus.BOOKED, m.Appointment.start_utc > now_utc())
            .order_by(m.Appointment.start_utc)))
        items = [_appt_dict(cfg, a) for a in appts]
        msg = ("Upcoming: " + "; ".join(f"{i['service']} on {i['spoken']}" for i in items) + ".") if items \
            else "I can't find any upcoming appointments for that number."
        return {"status": "ok", "caller_name": caller.name, "appointments": items, "message": msg}


def _inside_cutoff(cfg: TenantConfig, a: m.Appointment) -> bool:
    return a.start_utc - now_utc() < dt.timedelta(hours=cfg.rules.cancellation_cutoff_hours)


@tool("reschedule_appointment")
def reschedule_appointment(ctx: ToolContext, appointment_id: str = "", new_start: str = "",
                           provider: str | None = None) -> dict[str, Any]:
    now = now_utc()
    with session_scope() as s:
        cfg = _cfg(s, ctx)
        old = _get_appt(s, cfg, appointment_id)
        try:
            start_utc = parse_start(new_start, cfg.tz)
        except TimeParseError as exc:
            raise ToolError("invalid_start", str(exc)) from exc
        key = _idem_key(ctx, "reschedule", {"old": old.id, "start": start_utc.isoformat()})
        replay = s.scalar(select(m.Appointment).where(m.Appointment.idempotency_key == key))
        if replay is not None:
            return {"status": "ok", "replayed": True, **_appt_dict(cfg, replay), "message": "Already moved."}
        if old.status != m.AppointmentStatus.BOOKED:
            raise ToolError("not_active", "That appointment is no longer active.")
        if _inside_cutoff(cfg, old):
            raise ToolError("inside_cutoff", f"That appointment is less than {cfg.rules.cancellation_cutoff_hours} "
                            "hours away, so I can't move it here. I can take a message or transfer you.")
        svc = next((x for x in cfg.services if x.id == old.service.key), None)
        if svc is None:
            raise ToolError("unknown_service", "That service is no longer offered.")
        why = rules.violation(cfg, svc, start_utc, now)
        if why is not None:
            raise ToolError(why, _violation_message(cfg, why, start_utc),
                            alternatives=_alternatives(s, cfg, svc, start_utc, provider, exclude_id=old.id))
        provs = _providers(s, cfg, provider) if provider else \
            sorted(_providers(s, cfg, None), key=lambda p: p[1].id != old.provider_id)  # keep same provider if free
        _lock_providers(s, [row.id for _, row in provs] + [old.provider_id])
        block = rules.block_for(svc, start_utc)
        chosen = next((row for _pc, row in provs
                       if rules.is_free(block, _busy(s, cfg, row, block.start, block.end, exclude_id=old.id, fresh=True))),
                      None)
        if chosen is None:
            s.rollback()
            alts = _alternatives(s, cfg, svc, start_utc, provider, exclude_id=old.id)
            raise ToolError("slot_taken", f"Sorry, {speak(start_utc, cfg.tz)} isn't free. Your original "
                            f"appointment is unchanged. " + (f"Options: {'; '.join(a['spoken'] for a in alts)}." if alts else ""),
                            alternatives=alts)
        # One transaction: release old + book new. If the insert fails, both roll back together.
        old.status, old.cancelled_at = m.AppointmentStatus.CANCELLED, now
        old.calendar_sync = "delete_pending" if old.calendar_event_id or old.calendar_sync == "synced" else "not_required"
        s.flush()
        new = m.Appointment(
            tenant_id=cfg.id, caller_id=old.caller_id, service_id=old.service_id, provider=chosen,
            start_utc=start_utc, end_utc=start_utc + dt.timedelta(minutes=svc.duration_minutes),
            block_end_utc=block.end, status=m.AppointmentStatus.BOOKED, idempotency_key=key,
            source=ctx.channel, notes=old.notes, rescheduled_from_id=old.id, calendar_sync="pending")
        s.add(new)
        try:
            s.flush()
        except IntegrityError as exc:
            s.rollback()
            raise ToolError("slot_taken", "Sorry, that time was just taken. Your original appointment is unchanged.",
                            alternatives=_alternatives(s, cfg, svc, start_utc, provider)) from exc
        s.refresh(new)
        outbox.enqueue(s, tenant_id=cfg.id, channel="sms", template="sms_rescheduled",
                       to=_confirmation_number(ctx, new.caller.phone), dedupe_key=f"appt:{new.id}:rescheduled:sms",
                       values=_msg_values(cfg, new), caller=new.caller, appointment_id=new.id)
        s.add(m.AuditLog(tenant_id=cfg.id, actor=f"{ctx.channel}:{ctx.session_id or '-'}",
                         action="appointment_rescheduled", payload={"from": old.id, "to": new.id}))
        _notify_waitlist(s, cfg, old)
        out = {"status": "ok", **_appt_dict(cfg, new), "previous_appointment_id": old.id,
               "message": f"Moved to {speak(start_utc, cfg.tz)}. A text confirmation is on its way."}
    outbox.kick()
    return out


@tool("cancel_appointment")
def cancel_appointment(ctx: ToolContext, appointment_id: str = "") -> dict[str, Any]:
    with session_scope() as s:
        cfg = _cfg(s, ctx)
        a = _get_appt(s, cfg, appointment_id)
        if a.status == m.AppointmentStatus.CANCELLED:
            return {"status": "ok", "replayed": True, "message": "That appointment is already cancelled."}
        if a.status != m.AppointmentStatus.BOOKED:
            raise ToolError("not_active", "That appointment can't be cancelled.")
        if _inside_cutoff(cfg, a):
            raise ToolError("inside_cutoff", f"That appointment is less than {cfg.rules.cancellation_cutoff_hours} "
                            "hours away, so I can't cancel it here. I can take a message for the team or transfer you.")
        a.status, a.cancelled_at = m.AppointmentStatus.CANCELLED, now_utc()
        a.calendar_sync = "delete_pending" if a.calendar_event_id or a.calendar_sync == "synced" else "not_required"
        outbox.enqueue(s, tenant_id=cfg.id, channel="sms", template="sms_cancelled",
                       to=_confirmation_number(ctx, a.caller.phone), dedupe_key=f"appt:{a.id}:cancelled:sms",
                       values=_msg_values(cfg, a), caller=a.caller, appointment_id=a.id)
        s.add(m.AuditLog(tenant_id=cfg.id, actor=f"{ctx.channel}:{ctx.session_id or '-'}",
                         action="appointment_cancelled", payload={"appointment_id": a.id}))
        _notify_waitlist(s, cfg, a)
        out = {"status": "ok", "appointment_id": a.id,
               "message": f"Cancelled your {a.service.name} on {speak(a.start_utc, cfg.tz)}. A text is on its way."}
    outbox.kick()
    return out


@tool("transfer_to_human")
def transfer_to_human(ctx: ToolContext, reason: str = "") -> dict[str, Any]:
    with session_scope() as s:
        cfg = _cfg(s, ctx)
    if cfg.transfer_number and rules.is_staffed(cfg, now_utc()):
        return {"status": "ok", "action": "transfer",
                "message": "Tell the caller you're putting them through now, then transfer the call."}
    return {"status": "closed", "action": "take_message",
            "message": "The team isn't available right now. Offer to take a message so they call back."}


@tool("take_message")
def take_message(ctx: ToolContext, caller_name: str = "", message: str = "",
                 caller_phone: str | None = None) -> dict[str, Any]:
    with session_scope() as s:
        cfg = _cfg(s, ctx)
        name = clean_name(caller_name)
        if not name or not (message or "").strip():
            raise ToolError("invalid_arguments", "I need the caller's name and their message.")
        phone = _phone(cfg, caller_phone or ctx.caller_phone)
        body = clean_text(message, 2000)
        bm = m.BusinessMessage(tenant_id=cfg.id, call_id=ctx.session_id, caller_name=name, caller_phone=phone, body=body)
        s.add(bm)
        s.flush()
        if cfg.notification_email:
            outbox.enqueue(s, tenant_id=cfg.id, channel="email", template="email_message_taken",
                           to=cfg.notification_email, dedupe_key=f"bizmsg:{bm.id}",
                           values={"business": cfg.name, "caller": name, "caller_phone": phone,
                                   "when": speak(now_utc(), cfg.tz), "message": body})
    outbox.kick()
    return {"status": "ok", "message": "Message taken. Tell the caller the team will call them back."}


@tool("join_waitlist")
def join_waitlist(ctx: ToolContext, service: str | None = None, date_from: str = "", date_to: str | None = None,
                  caller_name: str = "", caller_phone: str | None = None) -> dict[str, Any]:
    with session_scope() as s:
        cfg = _cfg(s, ctx)
        svc = _service(cfg, service)
        try:
            d0 = parse_date(date_from) if date_from else today_local(cfg.tz)
            d1 = parse_date(date_to) if date_to else d0 + dt.timedelta(days=14)
        except TimeParseError as exc:
            raise ToolError("invalid_date", str(exc)) from exc
        phone = _phone(cfg, caller_phone or ctx.caller_phone)
        caller = _upsert_caller(s, cfg.id, phone, clean_name(caller_name) or None, None)
        svc_row = s.scalar(select(m.Service).where(m.Service.tenant_id == cfg.id, m.Service.key == svc.id))
        assert svc_row is not None
        s.add(m.WaitlistEntry(tenant_id=cfg.id, caller_id=caller.id, service_id=svc_row.id,
                              date_from=min(d0, d1), date_to=max(d0, d1)))
    return {"status": "ok", "message": "Added to the waiting list. We'll text if a slot opens up."}


def _notify_waitlist(s: Session, cfg: TenantConfig, freed: m.Appointment) -> None:
    """When a slot frees up, text waiting callers for that service and date (FR-22)."""
    day = freed.start_utc.astimezone(cfg.tz).date()
    entries = s.scalars(select(m.WaitlistEntry).where(
        m.WaitlistEntry.tenant_id == cfg.id, m.WaitlistEntry.service_id == freed.service_id,
        m.WaitlistEntry.status == "waiting", m.WaitlistEntry.date_from <= day, m.WaitlistEntry.date_to >= day,
    ).order_by(m.WaitlistEntry.created_at).limit(3))
    for e in entries:
        caller = s.get(m.Caller, e.caller_id)
        if caller is None or caller.id == freed.caller_id:
            continue
        outbox.enqueue(s, tenant_id=cfg.id, channel="sms", template="sms_waitlist_open", to=caller.phone,
                       dedupe_key=f"waitlist:{e.id}:{freed.id}", caller=caller,
                       values={"business": cfg.name, "service": freed.service.name,
                               "when": speak(freed.start_utc, cfg.tz),
                               "phone": cfg.business_phone or cfg.phone_number or ""})
        e.status, e.notified_at = "notified", now_utc()


def _fulfil_waitlist(s: Session, tenant_id: str, caller_id: int, service_id: int) -> None:
    for e in s.scalars(select(m.WaitlistEntry).where(
            m.WaitlistEntry.tenant_id == tenant_id, m.WaitlistEntry.caller_id == caller_id,
            m.WaitlistEntry.service_id == service_id, m.WaitlistEntry.status.in_(["waiting", "notified"]))):
        e.status = "booked"


def lookup_caller(tenant_id: str, phone: str | None) -> dict[str, Any] | None:
    """Returning-caller lookup at call start (FR-06)."""
    if not phone:
        return None
    with session_scope() as s:
        c = s.scalar(select(m.Caller).where(m.Caller.tenant_id == tenant_id, m.Caller.phone == phone))
        if c is None:
            return None
        nxt = s.scalar(select(m.Appointment).where(
            m.Appointment.tenant_id == tenant_id, m.Appointment.caller_id == c.id,
            m.Appointment.status == m.AppointmentStatus.BOOKED, m.Appointment.start_utc > now_utc())
            .order_by(m.Appointment.start_utc))
        cfg = get_config(s, tenant_id)
        return {"name": c.name, "opted_out": c.opted_out,
                "next_appointment": _appt_dict(cfg, nxt) if (nxt and cfg) else None}
