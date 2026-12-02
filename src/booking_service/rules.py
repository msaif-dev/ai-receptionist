"""Rules engine: opening hours, holidays, durations, buffers, notice and horizon (FR-20).

Pure functions over a TenantConfig and lists of busy intervals, so they are easy to test.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from booking_service.tenant_config import WEEKDAYS, ServiceCfg, TenantConfig, parse_time
from booking_service.timeutil import local_to_utc


@dataclass(frozen=True)
class Interval:
    start: dt.datetime
    end: dt.datetime

    def overlaps(self, other: Interval) -> bool:
        return self.start < other.end and other.start < self.end


@dataclass(frozen=True)
class Slot:
    start: dt.datetime
    end: dt.datetime
    provider_key: str


# Rule violation codes returned to callers / the model.
OUTSIDE_HOURS = "outside_hours"
HOLIDAY = "holiday"
TOO_SOON = "too_soon"
TOO_FAR = "too_far_ahead"
IN_PAST = "in_past"


def holiday_note(cfg: TenantConfig, day: dt.date) -> str | None:
    for h in cfg.holidays:
        if h.date == day:
            return h.note or "closed"
    return None


def day_intervals(cfg: TenantConfig, day: dt.date, kind: str = "open") -> list[Interval]:
    """Opening (or staffed) intervals for a local date, in UTC. Empty on holidays."""
    if kind == "open" and holiday_note(cfg, day):
        return []
    table = cfg.hours if kind == "open" else (cfg.staffed_hours or cfg.hours)
    out = []
    for a, b in table.get(WEEKDAYS[day.weekday()], []):
        start = local_to_utc(day, parse_time(a), cfg.tz)
        end = local_to_utc(day, parse_time(b), cfg.tz)
        if start is None or end is None:  # opening edge falls in a DST gap: skip that range
            continue
        out.append(Interval(start, end))
    return out


def horizon_end(cfg: TenantConfig, now: dt.datetime) -> dt.date:
    return now.astimezone(cfg.tz).date() + dt.timedelta(days=cfg.rules.max_days_ahead)


def earliest_start(cfg: TenantConfig, now: dt.datetime) -> dt.datetime:
    return now + dt.timedelta(minutes=cfg.rules.min_notice_minutes)


def violation(cfg: TenantConfig, svc: ServiceCfg, start: dt.datetime, now: dt.datetime) -> str | None:
    """Why a start time cannot be booked, ignoring other appointments. None if allowed."""
    if start <= now:
        return IN_PAST
    if start < earliest_start(cfg, now):
        return TOO_SOON
    local_day = start.astimezone(cfg.tz).date()
    if local_day > horizon_end(cfg, now):
        return TOO_FAR
    if holiday_note(cfg, local_day):
        return HOLIDAY
    end = start + dt.timedelta(minutes=svc.duration_minutes)
    if not any(iv.start <= start and end <= iv.end for iv in day_intervals(cfg, local_day)):
        return OUTSIDE_HOURS
    return None


def block_for(svc: ServiceCfg, start: dt.datetime) -> Interval:
    """The range an appointment occupies: duration plus the buffer after it."""
    return Interval(start, start + dt.timedelta(minutes=svc.duration_minutes + svc.buffer_minutes))


def is_free(block: Interval, busy: list[Interval]) -> bool:
    return not any(block.overlaps(b) for b in busy)


def candidate_starts(cfg: TenantConfig, svc: ServiceCfg, day: dt.date, now: dt.datetime) -> list[dt.datetime]:
    """Start times on a local day that satisfy every rule except availability."""
    step = dt.timedelta(minutes=cfg.rules.slot_step_minutes)
    dur = dt.timedelta(minutes=svc.duration_minutes)
    out = []
    for iv in day_intervals(cfg, day):
        t = iv.start
        while t + dur <= iv.end:
            if violation(cfg, svc, t, now) is None:
                out.append(t)
            t += step
    return out


def _minutes_of_day(t: dt.datetime, cfg: TenantConfig) -> int:
    lt = t.astimezone(cfg.tz)
    return lt.hour * 60 + lt.minute


PERIODS = {"morning": (0, 12 * 60), "afternoon": (12 * 60, 17 * 60), "evening": (17 * 60, 24 * 60)}


def parse_preferred(pref: str | None) -> tuple[str, int | tuple[int, int]] | None:
    """'14:30' -> ('exact', 870); 'afternoon' -> ('period', (720, 1020)); None -> None."""
    if not pref:
        return None
    p = pref.strip().lower()
    if p in PERIODS:
        return ("period", PERIODS[p])
    try:
        t = parse_time(p[:5])
        return ("exact", t.hour * 60 + t.minute)
    except (ValueError, IndexError):
        return None


def find_slots(
    cfg: TenantConfig,
    svc: ServiceCfg,
    days: list[dt.date],
    busy_by_provider: dict[str, list[Interval]],
    now: dt.datetime,
    preferred: str | None = None,
    limit: int = 5,
) -> list[Slot]:
    """Free slots across the given days and providers.

    One slot per start time (the first free provider), ordered by closeness to the
    preferred time if given, otherwise chronologically with a spread across the day.
    """
    by_start: dict[dt.datetime, Slot] = {}
    for day in days:
        for start in candidate_starts(cfg, svc, day, now):
            block = block_for(svc, start)
            for pkey, busy in busy_by_provider.items():
                if is_free(block, busy):
                    by_start.setdefault(start, Slot(start, start + dt.timedelta(minutes=svc.duration_minutes), pkey))
                    break
    slots = sorted(by_start.values(), key=lambda s: s.start)
    pref = parse_preferred(preferred)
    if pref is None:
        return _spread(slots, limit, cfg)
    kind, val = pref
    if kind == "period":
        lo, hi = val  # type: ignore[misc]
        inside = [s for s in slots if lo <= _minutes_of_day(s.start, cfg) < hi]
        return _spread(inside, limit, cfg) if inside else _spread(slots, limit, cfg)
    target = val
    slots.sort(key=lambda s: (s.start.astimezone(cfg.tz).date(), abs(_minutes_of_day(s.start, cfg) - target)))  # type: ignore[operator]
    return slots[:limit]


def _spread(slots: list[Slot], limit: int, cfg: TenantConfig) -> list[Slot]:
    """Prefer earliest day; within it, pick slots spread through the day rather than back-to-back."""
    if len(slots) <= limit:
        return slots
    first_day = slots[0].start.astimezone(cfg.tz).date()
    same_day = [s for s in slots if s.start.astimezone(cfg.tz).date() == first_day]
    if len(same_day) >= limit:
        stride = len(same_day) / limit
        return [same_day[int(i * stride)] for i in range(limit)]
    return slots[:limit]


def is_staffed(cfg: TenantConfig, now: dt.datetime) -> bool:
    day = now.astimezone(cfg.tz).date()
    if holiday_note(cfg, day):
        return False
    return any(iv.start <= now < iv.end for iv in day_intervals(cfg, day, kind="staffed"))


def describe_hours(cfg: TenantConfig) -> str:
    names = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday",
             "fri": "Friday", "sat": "Saturday", "sun": "Sunday"}
    parts = []
    for d in WEEKDAYS:
        ranges = cfg.hours.get(d)
        if ranges:
            parts.append(f"{names[d]} " + " and ".join(f"{a} to {b}" for a, b in ranges))
        else:
            parts.append(f"{names[d]} closed")
    return "; ".join(parts)
