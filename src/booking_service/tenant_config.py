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
SUPPORTED_LANGUAGES = {"en", "es", "ar", "ur"}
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
    # Optional speech-to-text settings passed to the voice platform as-is, e.g. a multilingual
    # transcriber: {"provider": "deepgram", "model": "nova-3", "language": "multi"}.
    transcriber: dict[str, Any] | None = None
    # Extra assistant fields passed through unchanged (e.g. a model fallback once verified with Vapi).
    extra: dict[str, Any] = Field(default_factory=dict)


class QueueCfg(_Strict):
    """Walk-in queue (FR-23)."""

    enabled: bool = False
    avg_minutes_per_customer: int = Field(default=15, ge=1, le=240)
    notify_at_position: int = Field(default=2, ge=1, le=20)


class RecallCampaignCfg(_Strict):
    """Outbound recall: call people whose last visit for a service is older than N months (FR-28)."""

    id: str
    service: str
    months_since_last: int = Field(default=6, ge=1, le=60)
    message: str = ("Hello {name}, this is {assistant} from {business}. It's been a while since your last "
                    "{service}. Would you like me to book your next one?")
    active: bool = True


class OutboundCfg(_Strict):
    """Outbound reminder and recall calls from fixed templates (FR-28)."""

    enabled: bool = False
    phone_number_id: str | None = None  # the voice platform's id of the number calls come from
    calling_hours: list[list[str]] = Field(default_factory=lambda: [["09:00", "19:00"]])
    calling_days: list[str] = Field(default_factory=lambda: ["mon", "tue", "wed", "thu", "fri"])
    max_attempts: int = Field(default=2, ge=1, le=5)
    retry_after_minutes: int = Field(default=120, ge=10)
    reminder_calls_hours_before: list[int] = Field(default_factory=list)
    reminder_message: str = ("Hello {name}, this is {assistant} from {business}, calling to remind you about "
                             "your {service} on {when}. Can you still make it?")
    recall_campaigns: list[RecallCampaignCfg] = Field(default_factory=list)


class CrmCfg(_Strict):
    """Where bookings and caller details are written (FR-37). Secrets are stored encrypted, not here."""

    provider: Literal["none", "webhook", "hubspot"] = "none"
    url: str | None = None  # webhook target


class PlanCfg(_Strict):
    """Pricing for usage reports and invoices (FR-38)."""

    monthly_fee: float = 0.0
    included_minutes: int = 0
    overage_per_minute: float = 0.0
    sms_price: float = 0.0
    currency: str = "USD"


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
    # Languages the assistant may switch to when the caller does (FR-10). First = default.
    languages: list[str] = Field(default_factory=lambda: ["en"])
    # Topics that always go to a person (FR-29 "when the tenant's rules require it").
    transfer_topics: list[str] = Field(default_factory=list)
    # Used for emergencies outside staffed hours (FR-31). Empty = tell the caller to call emergency services.
    emergency_transfer_number: str | None = None
    # Per-tenant text-agent model, overriding AGENT_MODEL / AGENT_FALLBACK_MODEL (section 5.2).
    agent_model: str | None = None
    agent_fallback_model: str | None = None
    # Web chat: prove the phone number with a texted code before booking (NFR-12).
    chat_phone_verification: bool = True
    cost_per_minute_target: float = 0.15
    walk_in_queue: QueueCfg = Field(default_factory=QueueCfg)
    outbound: OutboundCfg = Field(default_factory=OutboundCfg)
    crm: CrmCfg = Field(default_factory=CrmCfg)
    plan: PlanCfg = Field(default_factory=PlanCfg)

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
        for attr in ("phone_number", "business_phone", "transfer_number", "sms_from", "emergency_transfer_number"):
            val = getattr(self, attr)
            if val:
                setattr(self, attr, to_e164(val, self.region))
        if self.channels.whatsapp_number:
            self.channels.whatsapp_number = to_e164(self.channels.whatsapp_number, self.region)
        if not self.services:
            raise ValueError("at least one service is required")
        bad_lang = [x for x in self.languages if x not in SUPPORTED_LANGUAGES]
        if not self.languages or bad_lang:
            raise ValueError(f"languages must be a non-empty subset of {sorted(SUPPORTED_LANGUAGES)}")
        for c in self.outbound.recall_campaigns:
            if self.service(c.service) is None:
                raise ValueError(f"recall campaign {c.id}: unknown service {c.service!r}")
        for d in self.outbound.calling_days:
            if d not in WEEKDAYS:
                raise ValueError(f"outbound.calling_days: unknown weekday {d!r}")
        if self.crm.provider == "webhook" and not (self.crm.url or "").startswith("https://"):
            raise ValueError("crm.url must be an https:// URL for the webhook provider")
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
    "channels", "booking_link", "languages", "transfer_topics", "emergency_transfer_number", "agent_model",
    "agent_fallback_model", "chat_phone_verification", "cost_per_minute_target", "walk_in_queue", "outbound",
    "crm", "plan",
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
    tenant.config_version = (tenant.config_version or 0) + 1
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

# tenant id -> (config_version, config). Each worker process has its own copy; a cheap version
# check on every read means an edit made through any worker is picked up by all of them.
_cache: dict[str, tuple[int, TenantConfig]] = {}
_lock = threading.Lock()


def invalidate(tenant_id: str | None = None) -> None:
    with _lock:
        if tenant_id is None:
            _cache.clear()
        else:
            _cache.pop(tenant_id, None)


def get_config(session: Session, tenant_id: str) -> TenantConfig | None:
    version = session.scalar(select(m.Tenant.config_version).where(m.Tenant.id == tenant_id))
    if version is None:
        invalidate(tenant_id)
        return None
    with _lock:
        hit = _cache.get(tenant_id)
    if hit is not None and hit[0] == version:
        return hit[1]
    cfg = read_from_db(session, tenant_id)
    if cfg is not None:
        with _lock:
            _cache[tenant_id] = (version, cfg)
    return cfg


def bump_version(session: Session, tenant_id: str) -> None:
    """Mark a tenant's config as changed (for changes made outside save_to_db)."""
    t = session.get(m.Tenant, tenant_id)
    if t is not None:
        t.config_version = (t.config_version or 0) + 1
    invalidate(tenant_id)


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
