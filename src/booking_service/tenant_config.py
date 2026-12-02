"""Tenant configuration: schema, YAML loading, database sync and cached reads.

All business details (name, timezone, hours, services, FAQs, transfer number, voice,
greeting, rules) come from here, never from code (FR-33). YAML files seed the database;
the admin API edits the database copy without a redeploy (FR-34).
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import threading
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import phonenumbers
import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from booking_service import models as m

log = logging.getLogger(__name__)

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def to_e164(raw: str, region: str = "GB") -> str:
    """Normalise a phone number to E.164 or raise ValueError."""
    try:
        parsed = phonenumbers.parse(raw, region)
    except phonenumbers.NumberParseException as exc:
        raise ValueError(f"not a phone number: {raw!r}") from exc
    if not phonenumbers.is_possible_number(parsed) or not phonenumbers.is_valid_number(parsed):
        raise ValueError(f"not a valid phone number: {raw!r}")
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ServiceCfg(_Strict):
    id: str
    name: str
    duration_minutes: int = Field(gt=0, le=600)
    buffer_minutes: int = Field(default=0, ge=0, le=240)
    aliases: list[str] = Field(default_factory=list)
    price: str | None = None
    active: bool = True


class ProviderCfg(_Strict):
    id: str
    name: str
    calendar_id: str | None = None
    active: bool = True


class FaqCfg(_Strict):
    question: str
    answer: str
    keywords: list[str] = Field(default_factory=list)


class HolidayCfg(_Strict):
    date: dt.date
    note: str = ""


class RulesCfg(_Strict):
    min_notice_minutes: int = Field(default=120, ge=0)
    max_days_ahead: int = Field(default=60, ge=1, le=730)
    cancellation_cutoff_hours: int = Field(default=24, ge=0)
    slot_step_minutes: int = Field(default=15, ge=5, le=240)


class VoiceCfg(_Strict):
    provider: str = "vapi"
    voice_id: str = "Elliot"
    model_provider: str = "openai"
    model: str = "gpt-4o-mini"
    silence_timeout_s: int = 20
    max_duration_s: int = 900


class CalendarCfg(_Strict):
    provider: Literal["none", "google"] = "none"
    calendar_id: str | None = None


class ChannelsCfg(_Strict):
    web_chat: bool = True
    whatsapp: bool = False
    whatsapp_number: str | None = None


class TenantConfig(_Strict):
    """One business. This is exactly the shape of a `tenants/*.yaml` file."""

    id: str
    name: str
    status: Literal["active", "paused"] = "active"
    timezone: str
    region: str = "GB"
    locale: str = "en-GB"
    assistant_name: str = "Sam"
    business_type: str = "business"
    phone_number: str | None = None  # the number the AI answers
    business_phone: str | None = None  # main line; fallback when the system fails
    transfer_number: str | None = None
    notification_email: str | None = None
    sms_from: str | None = None
    greeting: str
    recording_notice: str | None = None
    address: str | None = None
    hours: dict[str, list[list[str]]]
    staffed_hours: dict[str, list[list[str]]] | None = None
    holidays: list[HolidayCfg] = Field(default_factory=list)
    rules: RulesCfg = Field(default_factory=RulesCfg)
    services: list[ServiceCfg]
    providers: list[ProviderCfg] = Field(default_factory=list)
    faqs: list[FaqCfg] = Field(default_factory=list)
    emergency_keywords: list[str] = Field(default_factory=list)
    emergency_message: str = (
        "That sounds like it could be an emergency. Please hang up and call your local emergency "
        "number now. I can also put you through to the team straight away."
    )
    price_list_enabled: bool = False
    reminders_hours_before: list[int] = Field(default_factory=lambda: [24, 2])
    missed_call_text_back: bool = True
    retention_days: int = Field(default=90, ge=1)
    minutes_cap: int | None = None
    voice: VoiceCfg = Field(default_factory=VoiceCfg)
    calendar: CalendarCfg = Field(default_factory=CalendarCfg)
    channels: ChannelsCfg = Field(default_factory=ChannelsCfg)
    booking_link: str | None = None

    @field_validator("id")
    @classmethod
    def _slug(cls, v: str) -> str:
        if not _SLUG.match(v):
            raise ValueError("id must be lower-case letters, digits and dashes (2-63 chars)")
        return v

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {v!r}") from exc
        return v

    @field_validator("hours", "staffed_hours")
    @classmethod
    def _hours(cls, v: dict[str, list[list[str]]] | None) -> dict[str, list[list[str]]] | None:
        if v is None:
            return v
        for day, ranges in v.items():
            if day not in WEEKDAYS:
                raise ValueError(f"unknown weekday {day!r}; use {WEEKDAYS}")
            for r in ranges:
                if len(r) != 2 or not all(_HHMM.match(x) for x in r):
                    raise ValueError(f"{day}: each range must be ['HH:MM', 'HH:MM']")
                if r[0] >= r[1]:
                    raise ValueError(f"{day}: range {r} closes before it opens")
        return v

    @model_validator(mode="after")
    def _numbers_and_refs(self) -> TenantConfig:
        for attr in ("phone_number", "business_phone", "transfer_number", "sms_from"):
            val = getattr(self, attr)
            if val:
                setattr(self, attr, to_e164(val, self.region))
        if self.channels.whatsapp_number:
            self.channels.whatsapp_number = to_e164(self.channels.whatsapp_number, self.region)
        if not self.services:
            raise ValueError("at least one service is required")
        ids = [s.id for s in self.services]
        if len(ids) != len(set(ids)):
            raise ValueError("service ids must be unique")
        if not self.providers:
            self.providers = [ProviderCfg(id="default", name=self.name, calendar_id=self.calendar.calendar_id)]
        return self

    # Convenience -----------------------------------------------------------------
    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def service(self, ref: str) -> ServiceCfg | None:
        """Find an active service by id, name or alias (case-insensitive)."""
        needle = ref.strip().lower()
        for s in self.services:
            if not s.active:
                continue
            if needle in {s.id.lower(), s.name.lower(), *(a.lower() for a in s.aliases)}:
                return s
        for s in self.services:  # loose match: "cleaning" -> "Teeth cleaning"
            if s.active and (needle in s.name.lower() or s.name.lower() in needle):
                return s
        return None

    def provider(self, ref: str) -> ProviderCfg | None:
        needle = ref.strip().lower()
        for p in self.providers:
            if p.active and needle in {p.id.lower(), p.name.lower()}:
                return p
        for p in self.providers:
            if p.active and needle in p.name.lower():
                return p
        return None


def parse_time(s: str) -> dt.time:
    h, mi = s.split(":")
    return dt.time(int(h), int(mi))


# --------------------------------------------------------------------------------------
# YAML <-> DB
# --------------------------------------------------------------------------------------


def load_yaml(path: Path) -> TenantConfig:
    with path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    return TenantConfig.model_validate(data)


def load_dir(directory: str | Path) -> list[TenantConfig]:
    out = []
    for p in sorted(Path(directory).glob("*.yaml")):
        if p.name.startswith("_"):
            continue  # templates
        out.append(load_yaml(p))
    return out


_SETTINGS_FIELDS = {
    "region", "locale", "assistant_name", "business_type", "sms_from", "greeting", "recording_notice",
    "address", "rules", "emergency_keywords", "emergency_message", "price_list_enabled",
    "reminders_hours_before", "missed_call_text_back", "retention_days", "voice", "calendar",
    "channels", "booking_link",
}


def save_to_db(session: Session, cfg: TenantConfig, actor: str = "system") -> m.Tenant:
    """Upsert a tenant and its child rows from a config. Services/providers are deactivated, not deleted."""
    data = cfg.model_dump(mode="json")
    tenant = session.get(m.Tenant, cfg.id)
    if tenant is None:
        tenant = m.Tenant(id=cfg.id)
        session.add(tenant)
    tenant.name = cfg.name
    tenant.timezone = cfg.timezone
    tenant.status = cfg.status
    tenant.phone_number = cfg.phone_number
    tenant.business_phone = cfg.business_phone
    tenant.transfer_number = cfg.transfer_number
    tenant.notification_email = cfg.notification_email
    tenant.minutes_cap = cfg.minutes_cap
    tenant.settings = {k: data[k] for k in _SETTINGS_FIELDS}
    session.flush()

    session.execute(delete(m.TenantHours).where(m.TenantHours.tenant_id == cfg.id))
    for kind, hours in (("open", cfg.hours), ("staffed", cfg.staffed_hours or {})):
        for day, ranges in hours.items():
            for a, b in ranges:
                session.add(m.TenantHours(tenant_id=cfg.id, kind=kind, weekday=WEEKDAYS.index(day),
                                          open_time=parse_time(a), close_time=parse_time(b)))
    session.execute(delete(m.TenantHoliday).where(m.TenantHoliday.tenant_id == cfg.id))
    for h in cfg.holidays:
        session.add(m.TenantHoliday(tenant_id=cfg.id, date=h.date, note=h.note))
    session.execute(delete(m.Faq).where(m.Faq.tenant_id == cfg.id))
    for f in cfg.faqs:
        session.add(m.Faq(tenant_id=cfg.id, question=f.question, answer=f.answer, keywords=f.keywords))

    existing = {s.key: s for s in session.scalars(select(m.Service).where(m.Service.tenant_id == cfg.id))}
    for s in cfg.services:
        row = existing.pop(s.id, None) or m.Service(tenant_id=cfg.id, key=s.id)
        row.name, row.duration_minutes, row.buffer_minutes = s.name, s.duration_minutes, s.buffer_minutes
        row.aliases, row.price_text, row.active = s.aliases, s.price, s.active
        session.add(row)
    for leftover in existing.values():
        leftover.active = False

    existing_p = {p.key: p for p in session.scalars(select(m.Provider).where(m.Provider.tenant_id == cfg.id))}
    for p in cfg.providers:
        prow = existing_p.pop(p.id, None) or m.Provider(tenant_id=cfg.id, key=p.id, lock_version=0)
        prow.name, prow.calendar_id, prow.active = p.name, p.calendar_id, p.active
        session.add(prow)
    for leftover_p in existing_p.values():
        leftover_p.active = False

    session.add(m.AuditLog(tenant_id=cfg.id, actor=actor, action="tenant_config_saved", payload={}))
    session.flush()
    invalidate(cfg.id)
    return tenant


def _fmt(t: dt.time) -> str:
    return t.strftime("%H:%M")


def read_from_db(session: Session, tenant_id: str) -> TenantConfig | None:
    tenant = session.get(m.Tenant, tenant_id)
    if tenant is None:
        return None
    hours: dict[str, list[list[str]]] = {}
    staffed: dict[str, list[list[str]]] = {}
    rows = session.scalars(select(m.TenantHours).where(m.TenantHours.tenant_id == tenant_id)
                           .order_by(m.TenantHours.weekday, m.TenantHours.open_time))
    for r in rows:
        target = hours if r.kind == "open" else staffed
        target.setdefault(WEEKDAYS[r.weekday], []).append([_fmt(r.open_time), _fmt(r.close_time)])
    data: dict[str, Any] = dict(tenant.settings or {})
    data.update(
        id=tenant.id, name=tenant.name, status=tenant.status, timezone=tenant.timezone,
        phone_number=tenant.phone_number, business_phone=tenant.business_phone,
        transfer_number=tenant.transfer_number, notification_email=tenant.notification_email,
        minutes_cap=tenant.minutes_cap, hours=hours, staffed_hours=staffed or None,
        holidays=[{"date": h.date, "note": h.note} for h in session.scalars(
            select(m.TenantHoliday).where(m.TenantHoliday.tenant_id == tenant_id).order_by(m.TenantHoliday.date))],
        faqs=[{"question": f.question, "answer": f.answer, "keywords": f.keywords} for f in session.scalars(
            select(m.Faq).where(m.Faq.tenant_id == tenant_id).order_by(m.Faq.id))],
        services=[{"id": s.key, "name": s.name, "duration_minutes": s.duration_minutes,
                   "buffer_minutes": s.buffer_minutes, "aliases": s.aliases, "price": s.price_text,
                   "active": s.active} for s in session.scalars(
            select(m.Service).where(m.Service.tenant_id == tenant_id).order_by(m.Service.id))],
        providers=[{"id": p.key, "name": p.name, "calendar_id": p.calendar_id, "active": p.active}
                   for p in session.scalars(
            select(m.Provider).where(m.Provider.tenant_id == tenant_id).order_by(m.Provider.id))],
    )
    return TenantConfig.model_validate(data)


# --------------------------------------------------------------------------------------
# Cache (configs are read on every tool call)
# --------------------------------------------------------------------------------------

_cache: dict[str, TenantConfig] = {}
_lock = threading.Lock()


def invalidate(tenant_id: str | None = None) -> None:
    with _lock:
        if tenant_id is None:
            _cache.clear()
        else:
            _cache.pop(tenant_id, None)


def get_config(session: Session, tenant_id: str) -> TenantConfig | None:
    with _lock:
        hit = _cache.get(tenant_id)
    if hit is not None:
        return hit
    cfg = read_from_db(session, tenant_id)
    if cfg is not None:
        with _lock:
            _cache[tenant_id] = cfg
    return cfg


def tenant_by_phone(session: Session, number: str) -> str | None:
    row = session.scalar(select(m.Tenant.id).where(m.Tenant.phone_number == number))
    if row:
        return row
    # WhatsApp numbers live in settings JSON; scan (few tenants).
    for t in session.scalars(select(m.Tenant)):
        if (t.settings or {}).get("channels", {}).get("whatsapp_number") == number:
            return t.id
    return None


def sync_from_dir(session: Session, directory: str | Path, overwrite: bool = False) -> list[str]:
    """Seed tenants from YAML files. Returns the tenant ids written.

    Without `overwrite`, tenants that already exist in the database are left alone, so edits
    made through the admin API survive a restart.
    """
    ids = []
    for cfg in load_dir(directory):
        if not overwrite and session.get(m.Tenant, cfg.id) is not None:
            continue
        save_to_db(session, cfg, actor="yaml-sync")
        ids.append(cfg.id)
    return ids
