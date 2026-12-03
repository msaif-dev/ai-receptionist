"""Time handling. Everything is stored in UTC and spoken in the tenant's timezone (NFR-07)."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from zoneinfo import ZoneInfo

UTC = dt.UTC

# Overridable clock so tests can freeze "now".
_clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(UTC)  # noqa: E731


def now_utc() -> dt.datetime:
    return _clock()


def set_clock(fn: Callable[[], dt.datetime] | None) -> None:
    global _clock
    _clock = fn or (lambda: dt.datetime.now(UTC))


def local_to_utc(day: dt.date, t: dt.time, tz: ZoneInfo) -> dt.datetime | None:
    """Convert a wall-clock time to UTC. Returns None if it does not exist (spring-forward gap).

    For an ambiguous time (autumn fall-back) the first occurrence is used.
    """
    naive = dt.datetime.combine(day, t)
    aware = naive.replace(tzinfo=tz, fold=0)
    as_utc = aware.astimezone(UTC)
    if as_utc.astimezone(tz).replace(tzinfo=None) != naive:
        return None
    return as_utc


class TimeParseError(ValueError):
    pass


def parse_start(value: str, tz: ZoneInfo) -> dt.datetime:
    """Parse a start time from a tool call. Naive values are read in the tenant's timezone."""
    raw = value.strip().replace(" ", "T", 1) if "T" not in value else value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError as exc:
        raise TimeParseError(f"start must be ISO 8601 like 2026-12-08T14:30, got {value!r}") from exc
    if parsed.tzinfo is None:
        utc = local_to_utc(parsed.date(), parsed.time(), tz)
        if utc is None:
            raise TimeParseError(f"{value} does not exist in {tz.key} (clocks change that night)")
        return utc
    return parsed.astimezone(UTC)


def parse_date(value: str) -> dt.date:
    try:
        return dt.date.fromisoformat(value.strip()[:10])
    except ValueError as exc:
        raise TimeParseError(f"date must be YYYY-MM-DD, got {value!r}") from exc


def to_local(t: dt.datetime, tz: ZoneInfo) -> dt.datetime:
    return t.astimezone(tz)


_DAYS = {
    "es": ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"],
    "ar": ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"],
    "ur": ["پیر", "منگل", "بدھ", "جمعرات", "جمعہ", "ہفتہ", "اتوار"],
}
_MONTHS = {
    "es": ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
           "noviembre", "diciembre"],
    "ar": ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر",
           "ديسمبر"],
    "ur": ["جنوری", "فروری", "مارچ", "اپریل", "مئی", "جون", "جولائی", "اگست", "ستمبر", "اکتوبر", "نومبر", "دسمبر"],
}


def speak(t: dt.datetime, tz: ZoneInfo, lang: str = "en") -> str:
    """Human wording for speech and messages, e.g. 'Tuesday 8 December at 2:30 PM'."""
    lt = t.astimezone(tz)
    if lang in _DAYS:
        day, month, hm = _DAYS[lang][lt.weekday()], _MONTHS[lang][lt.month - 1], lt.strftime("%H:%M")
        if lang == "es":
            return f"{day} {lt.day} de {month} a las {hm}"
        if lang == "ar":
            return f"{day} {lt.day} {month} الساعة {hm}"
        return f"{day} {lt.day} {month}، {hm} بجے"
    clock = lt.strftime("%I:%M %p").lstrip("0")
    if clock.endswith(":00 AM") or clock.endswith(":00 PM"):
        clock = clock.replace(":00", "")
    return f"{lt.strftime('%A')} {lt.day} {lt.strftime('%B')} at {clock}"


def iso_local(t: dt.datetime, tz: ZoneInfo) -> str:
    return t.astimezone(tz).isoformat(timespec="minutes")


def today_local(tz: ZoneInfo) -> dt.date:
    return now_utc().astimezone(tz).date()
