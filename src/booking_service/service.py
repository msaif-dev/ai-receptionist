"""Booking service: the tools voice and chat both call (section 5.4).

Rules, re-checks, confirmation, ownership and idempotency live here in code, not in a prompt.
`tenant_id` always comes from the authenticated request (ToolContext), never from the model.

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
import secrets
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from booking_service import integrations, outbox, rules
from booking_service import models as m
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
    "calls you back, or put you through to someone. (If it fails again, call transfer_to_human "
    "with reason 'system_error'.)"
)

# Channels where a person is talking to the AI and must confirm before anything changes.
CONVERSATION_CHANNELS = {"voice", "chat", "whatsapp"}
# Authenticated business systems and staff: trusted, may override caller-facing rules.
TRUSTED_CHANNELS = {"staff", "api"}

OTP_TTL = dt.timedelta(minutes=10)
OTP_MAX_ATTEMPTS = 5
OTP_PER_HOUR = 3


@dataclass
class ToolContext:
    """Who is asking. Filled in by the transport layer, never by the model."""

    tenant_id: str
    channel: str = "api"  # voice | chat | whatsapp | sms | api | staff
    session_id: str | None = None  # voice call id / chat thread id
    caller_phone: str | None = None  # verified number (voice caller ID, WhatsApp/SMS sender)
    request_id: str | None = None  # per-request id from the platform, used for idempotency
    actor: str | None = None  # staff user, for the audit log


class ToolError(Exception):
    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra

    def as_result(self) -> dict[str, Any]:
        return {"status": self.code, "message": self.message, **self.extra}


# --------------------------------------------------------------------------------------
# Tool wrapper: timing, one silent retry, error handling, audit trail (NFR-15, section 5.5)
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
            # Ignore arguments the tool does not take (models sometimes add extras, e.g. a tenant id).
            kwargs = {k: v for k, v in kwargs.items() if k in params and v is not None}
            try:
                sig.bind(ctx, **kwargs)
                kwargs_err: str | None = None
            except TypeError as exc:
                kwargs_err = str(exc)
            result: dict[str, Any] = {}
            for attempt in (1, 2):
                try:
                    if kwargs_err:
                        raise ToolError("invalid_arguments", f"Invalid arguments: {kwargs_err}")
                    result = fn(ctx, **kwargs)
                    status, code = "ok", str(result.get("status", "ok"))
                    break
                except ToolError as exc:
                    result, status, code = exc.as_result(), "rejected", exc.code
                    break
                except Exception:
                    # One silent retry (database hiccup, vendor blip). Writes are idempotent, so
                    # retrying a half-done booking returns the original result.
                    log.exception("tool %s failed (attempt %s)", name, attempt)
                    result = {"status": "error", "message": TOOL_FAILURE_MESSAGE}
                    status, code = "error", "error"
                    if attempt == 1:
                        time.sleep(0.2)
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
    if cfg.status != "active" and ctx.channel not in TRUSTED_CHANNELS:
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
        raise ToolError("phone_required", "I need a phone number for that.")
    try:
        return to_e164(raw, cfg.region)
    except ValueError as exc:
        raise ToolError("invalid_phone", "That phone number doesn't look right. Could you repeat it?") from exc


def _lang(cfg: TenantConfig, language: str | None) -> str | None:
    code = (language or "").strip().lower()[:2]
    return code if code in cfg.languages else None


def _busy(s: Session, cfg: TenantConfig, provider: m.Provider, start: dt.datetime, end: dt.datetime,
          exclude_id: str | None = None, fresh: bool = False) -> list[rules.Interval]:
    q = select(m.Appointment).where(
        m.Appointment.tenant_id == cfg.id, m.Appointment.provider_id == provider.id,
        m.Appointment.status == m.AppointmentStatus.BOOKED,
        m.Appointment.start_utc < end, m.Appointment.block_end_utc > start)
    busy = [rules.Interval(a.start_utc, a.block_end_utc) for a in s.scalars(q) if a.id != exclude_id]
    calendar_id = provider.calendar_id or cfg.calendar.calendar_id
    if cfg.calendar.provider != "none" and calendar_id:
        try:
            adapter = cal.get_adapter(cfg.calendar.provider, cfg.id, s)
            for a, b in cal.busy_cache.get(adapter, calendar_id, start, end, fresh):
                busy.append(rules.Interval(a, b))
        except Exception as exc:  # DB stays the source of truth if the calendar is slow or down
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


def _upsert_caller(s: Session, tenant_id: str, phone: str, name: str | None, email: str | None,
                   language: str | None = None, verified: bool = False) -> m.Caller:
    caller = s.scalar(select(m.Caller).where(m.Caller.tenant_id == tenant_id, m.Caller.phone == phone))
    if caller is None:
        caller = m.Caller(tenant_id=tenant_id, phone=phone)
        s.add(caller)
    if name:
        caller.name = name
    if email:
        caller.email = email
    if language:
        caller.language = language
    if verified:
        caller.phone_verified = True
    s.flush()
    return caller


def _verified_phones(s: Session, ctx: ToolContext) -> set[str]:
    """Numbers this conversation has proven it owns: the calling number, or a code it entered."""
    phones = {ctx.caller_phone} if ctx.caller_phone else set()
    if ctx.session_id:
        phones |= set(s.scalars(select(m.PhoneVerification.phone).where(
            m.PhoneVerification.tenant_id == ctx.tenant_id, m.PhoneVerification.session_id == ctx.session_id,
            m.PhoneVerification.verified_at.is_not(None))))
    return phones


def _confirmation_number(s: Session, ctx: ToolContext, booked_phone: str) -> str | None:
    """Where the confirmation SMS goes (NFR-12). Never a number the conversation has not proven."""
    if ctx.channel in TRUSTED_CHANNELS:
        return booked_phone
    if ctx.caller_phone:  # voice, WhatsApp, SMS: only the verified sender
        return ctx.caller_phone
    return booked_phone if booked_phone in _verified_phones(s, ctx) else None


def _require_confirmation(ctx: ToolContext, caller_confirmed: bool | None) -> None:
    """FR-13: nothing changes until the caller has said yes to the read-back."""
    if ctx.channel in CONVERSATION_CHANNELS and caller_confirmed is not True:
        raise ToolError("confirmation_required",
                        "Read the details back to the caller and wait for a clear yes. Then call this tool again "
                        "with caller_confirmed set to true.")


def _check_owner(s: Session, ctx: ToolContext, a: m.Appointment, caller_name: str | None) -> None:
    """Only the appointment's owner (or staff) may change it."""
    if ctx.channel in TRUSTED_CHANNELS or a.caller.phone in _verified_phones(s, ctx):
        return
    given = clean_name(caller_name or "").lower().split()
    stored = (a.caller.name or "").lower().split()
    if not given or not stored or given[0] != stored[0]:
        raise ToolError("verification_required",
                        "For privacy, please give the name the appointment was booked under (caller_name).")


def _msg_values(cfg: TenantConfig, a: m.Appointment, lang: str = "en") -> dict[str, Any]:
    multi = len([p for p in cfg.providers if p.active]) > 1
    return {
        "business": cfg.name, "service": a.service.name, "when": speak(a.start_utc, cfg.tz, lang),
        "with_provider": f" ({a.provider.name})" if multi and lang != "en" else
                         (f" with {a.provider.name}" if multi else ""), "ref": a.id[:8].upper(),
        "phone": cfg.business_phone or cfg.phone_number or "", "name": a.caller.name or "",
        "address": cfg.address or "", "cutoff": cfg.rules.cancellation_cutoff_hours,
    }


def _notify_change(s: Session, cfg: TenantConfig, ctx: ToolContext, a: m.Appointment, change: str) -> None:
    """Template SMS (and email if known) for booked / rescheduled / cancelled, plus the CRM event."""
    lang = a.caller.language or "en"
    sms_to = _confirmation_number(s, ctx, a.caller.phone)
    if sms_to:
        outbox.enqueue(s, tenant_id=cfg.id, channel="sms", template=f"sms_{change}", to=sms_to,
                       dedupe_key=f"appt:{a.id}:{change}:sms", values=_msg_values(cfg, a, lang),
                       caller=a.caller, appointment_id=a.id, lang=lang)
    if a.caller.email:
        outbox.enqueue(s, tenant_id=cfg.id, channel="email", template=f"email_{change}", to=a.caller.email,
                       dedupe_key=f"appt:{a.id}:{change}:email", values=_msg_values(cfg, a), caller=a.caller,
                       appointment_id=a.id)
    integrations.enqueue(s, cfg, f"appointment.{change}", a)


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


def _audit(s: Session, cfg: TenantConfig, ctx: ToolContext, action: str, payload: dict[str, Any]) -> None:
    actor = ctx.actor or f"{ctx.channel}:{ctx.session_id or '-'}"
    s.add(m.AuditLog(tenant_id=cfg.id, actor=actor[:100], action=action, payload=payload))


# --------------------------------------------------------------------------------------
# Information
# --------------------------------------------------------------------------------------


@tool("get_business_info")
def get_business_info(ctx: ToolContext, topic: str = "") -> dict[str, Any]:
    with session_scope() as s:
        cfg = _cfg(s, ctx)
    t = (topic or "").lower()
    for rule_topic in cfg.transfer_topics:  # FR-29: tenant says these always go to a person
        if rule_topic.lower() in t:
            return {"status": "transfer_required",
                    "message": f"Questions about {rule_topic} are handled by the team. Call transfer_to_human "
                               f"with reason '{rule_topic}'."}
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
        if priced:
            return {"status": "ok", "answer": "Prices: " + "; ".join(priced) + "."}
        return {"status": "unknown", "message": "No price list is available. Offer to take a message."}
    if best is not None:
        return {"status": "ok", "answer": best.answer}
    return {"status": "unknown",
            "message": "I don't have that information. Say you don't know and offer to transfer or take a message."}


# --------------------------------------------------------------------------------------
# Availability and booking
# --------------------------------------------------------------------------------------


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
                     provider: str | None = None, caller_confirmed: bool | None = None,
                     language: str | None = None) -> dict[str, Any]:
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
        staff_override = ctx.channel == "staff" and why in (rules.TOO_SOON, rules.TOO_FAR, rules.OUTSIDE_HOURS)
        if why is not None and not staff_override:
            alts = _alternatives(s, cfg, svc, start_utc, provider)
            raise ToolError(why, _violation_message(cfg, why, start_utc), alternatives=alts)
        _require_confirmation(ctx, caller_confirmed)
        verified = ctx.channel in TRUSTED_CHANNELS or phone in _verified_phones(s, ctx)
        if ctx.channel == "chat" and cfg.chat_phone_verification and not verified:
            raise ToolError("phone_verification_required",
                            "Before I book, I need to confirm the phone number. Call send_verification_code with "
                            "the number, ask the person for the 6-digit code, then call check_verification_code.")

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
        caller = _upsert_caller(s, cfg.id, phone, name, email_clean, _lang(cfg, language), verified)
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
        _notify_change(s, cfg, ctx, appt, "booked")
        _fulfil_waitlist(s, cfg.id, caller.id, svc_row.id)
        _audit(s, cfg, ctx, "appointment_booked", {"appointment_id": appt.id})
        texted = _confirmation_number(s, ctx, phone) is not None
        out = {"status": "ok", **_appt_dict(cfg, appt),
               "message": f"Booked: {svc.name} on {speak(start_utc, cfg.tz)}. "
                          + ("A confirmation text is on its way." if texted else
                             f"Give the caller the reference {appt.id[:8].upper()}.")}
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
        verified = ctx.channel in TRUSTED_CHANNELS or phone in _verified_phones(s, ctx)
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
                           provider: str | None = None, caller_confirmed: bool | None = None,
                           caller_name: str | None = None) -> dict[str, Any]:
    now = now_utc()
    staff = ctx.channel == "staff"
    with session_scope() as s:
        cfg = _cfg(s, ctx)
        old = _get_appt(s, cfg, appointment_id)
        _check_owner(s, ctx, old, caller_name)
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
        if _inside_cutoff(cfg, old) and not staff:
            raise ToolError("inside_cutoff", f"That appointment is less than {cfg.rules.cancellation_cutoff_hours} "
                            "hours away, so I can't move it here. I can take a message or transfer you.")
        svc = next((x for x in cfg.services if x.id == old.service.key), None)
        if svc is None:
            raise ToolError("unknown_service", "That service is no longer offered.")
        why = rules.violation(cfg, svc, start_utc, now)
        if why is not None and not (staff and why in (rules.TOO_SOON, rules.TOO_FAR, rules.OUTSIDE_HOURS)):
            raise ToolError(why, _violation_message(cfg, why, start_utc),
                            alternatives=_alternatives(s, cfg, svc, start_utc, provider, exclude_id=old.id))
        _require_confirmation(ctx, caller_confirmed)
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
        _notify_change(s, cfg, ctx, new, "rescheduled")
        _audit(s, cfg, ctx, "appointment_rescheduled", {"from": old.id, "to": new.id})
        _notify_waitlist(s, cfg, old)
        out = {"status": "ok", **_appt_dict(cfg, new), "previous_appointment_id": old.id,
               "message": f"Moved to {speak(start_utc, cfg.tz)}. A confirmation is on its way."}
    outbox.kick()
    return out


@tool("cancel_appointment")
def cancel_appointment(ctx: ToolContext, appointment_id: str = "", caller_confirmed: bool | None = None,
                       caller_name: str | None = None) -> dict[str, Any]:
    with session_scope() as s:
        cfg = _cfg(s, ctx)
        a = _get_appt(s, cfg, appointment_id)
        _check_owner(s, ctx, a, caller_name)
        if a.status == m.AppointmentStatus.CANCELLED:
            return {"status": "ok", "replayed": True, "message": "That appointment is already cancelled."}
        if a.status != m.AppointmentStatus.BOOKED:
            raise ToolError("not_active", "That appointment can't be cancelled.")
        if _inside_cutoff(cfg, a) and ctx.channel != "staff":
            raise ToolError("inside_cutoff", f"That appointment is less than {cfg.rules.cancellation_cutoff_hours} "
                            "hours away, so I can't cancel it here. I can take a message for the team or transfer you.")
        _require_confirmation(ctx, caller_confirmed)
        a.status, a.cancelled_at = m.AppointmentStatus.CANCELLED, now_utc()
        a.calendar_sync = "delete_pending" if a.calendar_event_id or a.calendar_sync == "synced" else "not_required"
        _notify_change(s, cfg, ctx, a, "cancelled")
        _audit(s, cfg, ctx, "appointment_cancelled", {"appointment_id": a.id})
        _notify_waitlist(s, cfg, a)
        out = {"status": "ok", "appointment_id": a.id,
               "message": f"Cancelled your {a.service.name} on {speak(a.start_utc, cfg.tz)}. A confirmation is on its way."}
    outbox.kick()
    return out


# --------------------------------------------------------------------------------------
# Handoff
# --------------------------------------------------------------------------------------


def _record_transfer(s: Session, ctx: ToolContext, number: str, emergency: bool = False) -> None:
    """Remember the approved transfer number for this call (used by transfer-destination-request)."""
    if ctx.session_id:
        call = s.get(m.Call, ctx.session_id)
        if call is not None and call.tenant_id == ctx.tenant_id:
            call.transfer_to = number
            call.emergency_handled = call.emergency_handled or emergency


@tool("transfer_to_human")
def transfer_to_human(ctx: ToolContext, reason: str = "") -> dict[str, Any]:
    """FR-29/30/31 and NFR-04: who to transfer to depends on the reason and staffed hours."""
    go = {"status": "ok", "action": "transfer",
          "message": "Tell the caller you're putting them through now, then transfer the call."}
    with session_scope() as s:
        cfg = _cfg(s, ctx)
        r = (reason or "").lower()
        staffed = bool(cfg.transfer_number) and rules.is_staffed(cfg, now_utc())
        if "emergency" in r:
            number = cfg.transfer_number if staffed else cfg.emergency_transfer_number
            if not number:
                return {"status": "closed", "action": "emergency_services",
                        "message": f"Nobody can take the call right now. Say: {cfg.emergency_message.strip()}"}
            _record_transfer(s, ctx, number, emergency=True)
            return go
        if "system" in r:  # the booking system keeps failing: send the caller to a person or the main line
            number = cfg.transfer_number if staffed else cfg.business_phone
            if number:
                _record_transfer(s, ctx, number)
                return go
        elif staffed and cfg.transfer_number:
            _record_transfer(s, ctx, cfg.transfer_number)
            return go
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


# --------------------------------------------------------------------------------------
# Waiting list (FR-22)
# --------------------------------------------------------------------------------------


@tool("join_waitlist")
def join_waitlist(ctx: ToolContext, service: str | None = None, date_from: str = "", date_to: str | None = None,
                  caller_name: str = "", caller_phone: str | None = None, language: str | None = None) -> dict[str, Any]:
    with session_scope() as s:
        cfg = _cfg(s, ctx)
        svc = _service(cfg, service)
        try:
            d0 = parse_date(date_from) if date_from else today_local(cfg.tz)
            d1 = parse_date(date_to) if date_to else d0 + dt.timedelta(days=14)
        except TimeParseError as exc:
            raise ToolError("invalid_date", str(exc)) from exc
        phone = _phone(cfg, caller_phone or ctx.caller_phone)
        caller = _upsert_caller(s, cfg.id, phone, clean_name(caller_name) or None, None, _lang(cfg, language),
                                phone in _verified_phones(s, ctx))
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
        if caller is None or caller.id == freed.caller_id or not caller.phone_verified:
            continue
        lang = caller.language or "en"
        outbox.enqueue(s, tenant_id=cfg.id, channel="sms", template="sms_waitlist_open", to=caller.phone,
                       dedupe_key=f"waitlist:{e.id}:{freed.id}", caller=caller, lang=lang,
                       values={"business": cfg.name, "service": freed.service.name,
                               "when": speak(freed.start_utc, cfg.tz, lang),
                               "phone": cfg.business_phone or cfg.phone_number or ""})
        e.status, e.notified_at = "notified", now_utc()


def _fulfil_waitlist(s: Session, tenant_id: str, caller_id: int, service_id: int) -> None:
    for e in s.scalars(select(m.WaitlistEntry).where(
            m.WaitlistEntry.tenant_id == tenant_id, m.WaitlistEntry.caller_id == caller_id,
            m.WaitlistEntry.service_id == service_id, m.WaitlistEntry.status.in_(["waiting", "notified"]))):
        e.status = "booked"


# --------------------------------------------------------------------------------------
# Phone verification for web chat (NFR-12)
# --------------------------------------------------------------------------------------


def _code_hash(tenant_id: str, phone: str, code: str) -> str:
    return hashlib.sha256(f"{tenant_id}:{phone}:{code}".encode()).hexdigest()


@tool("send_verification_code")
def send_verification_code(ctx: ToolContext, caller_phone: str = "", language: str | None = None) -> dict[str, Any]:
    with session_scope() as s:
        cfg = _cfg(s, ctx)
        phone = _phone(cfg, caller_phone)
        if phone in _verified_phones(s, ctx):
            return {"status": "ok", "already_verified": True, "message": "That number is already confirmed."}
        if not ctx.session_id:
            raise ToolError("no_session", "Phone verification needs a conversation session.")
        since = now_utc() - dt.timedelta(hours=1)
        recent = s.scalar(select(func.count(m.PhoneVerification.id)).where(
            m.PhoneVerification.tenant_id == cfg.id, m.PhoneVerification.phone == phone,
            m.PhoneVerification.created_at >= since)) or 0
        if recent >= OTP_PER_HOUR:
            raise ToolError("rate_limited", "Too many codes were requested for that number. Please try again "
                                            "later, or call us.")
        code = f"{secrets.randbelow(10**6):06d}"
        pv = m.PhoneVerification(tenant_id=cfg.id, session_id=ctx.session_id, phone=phone,
                                 code_hash=_code_hash(cfg.id, phone, code), expires_at=now_utc() + OTP_TTL)
        s.add(pv)
        s.flush()
        outbox.enqueue(s, tenant_id=cfg.id, channel="sms", template="sms_verify_code", to=phone,
                       dedupe_key=f"otp:{pv.id}", values={"business": cfg.name, "code": code},
                       lang=_lang(cfg, language) or "en")
    outbox.kick()
    return {"status": "ok", "message": "I've texted a 6-digit code to that number. Ask the person to type it in."}


@tool("check_verification_code")
def check_verification_code(ctx: ToolContext, caller_phone: str = "", code: str = "") -> dict[str, Any]:
    with session_scope() as s:
        cfg = _cfg(s, ctx)
        phone = _phone(cfg, caller_phone)
        pv = s.scalars(select(m.PhoneVerification).where(
            m.PhoneVerification.tenant_id == cfg.id, m.PhoneVerification.session_id == (ctx.session_id or ""),
            m.PhoneVerification.phone == phone, m.PhoneVerification.verified_at.is_(None))
            .order_by(m.PhoneVerification.id.desc())).first()
        if pv is None or pv.expires_at < now_utc():
            raise ToolError("code_expired", "That code has expired or was never sent. Offer to send a new one.")
        pv.attempts += 1
        if pv.attempts > OTP_MAX_ATTEMPTS:
            raise ToolError("too_many_attempts", "Too many wrong codes. Offer to send a new one.")
        digits = "".join(ch for ch in (code or "") if ch.isdigit())
        if not secrets.compare_digest(pv.code_hash, _code_hash(cfg.id, phone, digits)):
            return {"status": "wrong_code", "message": "That code isn't right. Ask them to check and type it again."}
        pv.verified_at = now_utc()
        caller = s.scalar(select(m.Caller).where(m.Caller.tenant_id == cfg.id, m.Caller.phone == phone))
        if caller is not None:
            caller.phone_verified = True
    return {"status": "ok", "message": "Number confirmed."}


# --------------------------------------------------------------------------------------
# Walk-in queue (FR-23)
# --------------------------------------------------------------------------------------


def _queue_enabled(cfg: TenantConfig) -> None:
    if not cfg.walk_in_queue.enabled:
        raise ToolError("queue_not_available", "This business doesn't run a walk-in queue.")


def _avg_minutes(s: Session, cfg: TenantConfig) -> float:
    """Recent average time between people being served, else the configured figure."""
    since = now_utc() - dt.timedelta(hours=3)
    served = list(s.scalars(select(m.QueueEntry.served_at).where(
        m.QueueEntry.tenant_id == cfg.id, m.QueueEntry.status == "served", m.QueueEntry.served_at >= since)
        .order_by(m.QueueEntry.served_at)))
    if len(served) >= 4:
        gaps = [(b - a).total_seconds() / 60 for a, b in zip(served, served[1:], strict=False) if a and b]
        if gaps:
            return max(1.0, sum(gaps) / len(gaps))
    return float(cfg.walk_in_queue.avg_minutes_per_customer)


def queue_position(s: Session, e: m.QueueEntry) -> int:
    ahead = s.scalar(select(func.count(m.QueueEntry.id)).where(
        m.QueueEntry.tenant_id == e.tenant_id, m.QueueEntry.status == "waiting", m.QueueEntry.id < e.id)) or 0
    return int(ahead) + 1


def _queue_answer(s: Session, cfg: TenantConfig, e: m.QueueEntry) -> dict[str, Any]:
    pos = queue_position(s, e)
    wait = int(round((pos - 1) * _avg_minutes(s, cfg)))
    return {"status": "ok", "position": pos, "expected_wait_minutes": wait,
            "message": f"You're number {pos} in the queue. The wait is about {wait} minutes."}


@tool("join_queue")
def join_queue(ctx: ToolContext, caller_name: str = "", caller_phone: str | None = None,
               language: str | None = None) -> dict[str, Any]:
    with session_scope() as s:
        cfg = _cfg(s, ctx)
        _queue_enabled(cfg)
        now = now_utc()
        if not any(iv.start <= now < iv.end for iv in rules.day_intervals(cfg, now.astimezone(cfg.tz).date())):
            raise ToolError("queue_closed", "The walk-in queue only runs during opening hours.")
        phone = _phone(cfg, caller_phone or ctx.caller_phone)
        caller = _upsert_caller(s, cfg.id, phone, clean_name(caller_name) or None, None, _lang(cfg, language),
                                phone in _verified_phones(s, ctx) or ctx.channel in TRUSTED_CHANNELS)
        e = s.scalar(select(m.QueueEntry).where(m.QueueEntry.tenant_id == cfg.id, m.QueueEntry.caller_id == caller.id,
                                                m.QueueEntry.status == "waiting"))
        if e is None:
            e = m.QueueEntry(tenant_id=cfg.id, caller_id=caller.id)
            s.add(e)
            s.flush()
            answer = _queue_answer(s, cfg, e)
            sms_to = _confirmation_number(s, ctx, phone)
            if sms_to:
                lang = caller.language or "en"
                outbox.enqueue(s, tenant_id=cfg.id, channel="sms", template="sms_queue_joined", to=sms_to,
                               dedupe_key=f"queue:{e.id}:joined", caller=caller, lang=lang,
                               values={"business": cfg.name, "position": answer["position"],
                                       "wait": answer["expected_wait_minutes"]})
        else:
            answer = _queue_answer(s, cfg, e) | {"already_in_queue": True}
        answer["queue_entry_id"] = e.id
    outbox.kick()
    return answer


@tool("queue_status")
def queue_status(ctx: ToolContext, caller_phone: str | None = None) -> dict[str, Any]:
    with session_scope() as s:
        cfg = _cfg(s, ctx)
        _queue_enabled(cfg)
        phone = _phone(cfg, caller_phone or ctx.caller_phone)
        e = s.scalar(select(m.QueueEntry).join(m.Caller, m.Caller.id == m.QueueEntry.caller_id).where(
            m.QueueEntry.tenant_id == cfg.id, m.Caller.phone == phone, m.QueueEntry.status == "waiting"))
        if e is None:
            waiting = s.scalar(select(func.count(m.QueueEntry.id)).where(
                m.QueueEntry.tenant_id == cfg.id, m.QueueEntry.status == "waiting")) or 0
            wait = int(round(waiting * _avg_minutes(s, cfg)))
            return {"status": "not_in_queue", "people_waiting": waiting, "expected_wait_minutes": wait,
                    "message": f"You're not in the queue. {waiting} people are waiting, about {wait} minutes."}
        return _queue_answer(s, cfg, e)


@tool("leave_queue")
def leave_queue(ctx: ToolContext, caller_phone: str | None = None) -> dict[str, Any]:
    with session_scope() as s:
        cfg = _cfg(s, ctx)
        _queue_enabled(cfg)
        phone = _phone(cfg, caller_phone or ctx.caller_phone)
        e = s.scalar(select(m.QueueEntry).join(m.Caller, m.Caller.id == m.QueueEntry.caller_id).where(
            m.QueueEntry.tenant_id == cfg.id, m.Caller.phone == phone, m.QueueEntry.status == "waiting"))
        if e is None:
            return {"status": "not_in_queue", "message": "You're not in the queue."}
        e.status = "left"
    return {"status": "ok", "message": "You've left the queue."}


def queue_mark(tenant_id: str, entry_id: int, status: str, actor: str = "staff") -> dict[str, Any]:
    """Staff action: served / left / no_show. Texts whoever is now near the front."""
    if status not in ("served", "left", "no_show"):
        raise ToolError("invalid_status", "status must be served, left or no_show")
    with session_scope() as s:
        cfg = get_config(s, tenant_id)
        e = s.get(m.QueueEntry, entry_id)
        if cfg is None or e is None or e.tenant_id != tenant_id:
            raise ToolError("not_found", "No such queue entry.")
        e.status = status
        if status == "served":
            e.served_at = now_utc()
        s.flush()
        waiting = list(s.scalars(select(m.QueueEntry).where(
            m.QueueEntry.tenant_id == tenant_id, m.QueueEntry.status == "waiting").order_by(m.QueueEntry.id)
            .limit(cfg.walk_in_queue.notify_at_position)))
        for i, w in enumerate(waiting):
            if w.notified_at is None:
                caller = s.get(m.Caller, w.caller_id)
                if caller is not None and caller.phone_verified:
                    lang = caller.language or "en"
                    outbox.enqueue(s, tenant_id=tenant_id, channel="sms", template="sms_queue_next", to=caller.phone,
                                   dedupe_key=f"queue:{w.id}:next", caller=caller, lang=lang,
                                   values={"business": cfg.name, "position": i})
                w.notified_at = now_utc()
        s.add(m.AuditLog(tenant_id=tenant_id, actor=actor, action=f"queue_{status}", payload={"entry": entry_id}))
    outbox.kick()
    return {"status": "ok"}


# --------------------------------------------------------------------------------------
# Outbound-call opt-out (FR-28)
# --------------------------------------------------------------------------------------


@tool("opt_out_of_calls")
def opt_out_of_calls(ctx: ToolContext) -> dict[str, Any]:
    with session_scope() as s:
        cfg = _cfg(s, ctx)
        if not ctx.caller_phone:
            raise ToolError("phone_required", "Only available on a phone call.")
        caller = _upsert_caller(s, cfg.id, ctx.caller_phone, None, None, verified=True)
        caller.call_opted_out = True
        s.execute(update(m.OutboundCall).where(m.OutboundCall.tenant_id == cfg.id,
                                               m.OutboundCall.caller_id == caller.id,
                                               m.OutboundCall.status == "queued").values(status="skipped"))
        _audit(s, cfg, ctx, "call_opt_out", {"caller_id": caller.id})
    return {"status": "ok", "message": "Done. We won't call this number again. Apologise for the interruption."}


# --------------------------------------------------------------------------------------
# Lookups used by transports
# --------------------------------------------------------------------------------------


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
        return {"name": c.name, "opted_out": c.opted_out, "language": c.language,
                "next_appointment": _appt_dict(cfg, nxt) if (nxt and cfg) else None}
