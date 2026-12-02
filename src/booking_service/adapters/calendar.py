"""Calendar adapters. Postgres is the source of truth; the calendar is a synchronised copy."""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import quote

from booking_service.adapters.http import ExternalError, request
from booking_service.settings import get_settings

log = logging.getLogger(__name__)


@dataclass
class EventData:
    summary: str
    description: str
    start: dt.datetime
    end: dt.datetime
    timezone: str


class CalendarAdapter(Protocol):
    name: str

    def busy(self, calendar_id: str, start: dt.datetime, end: dt.datetime) -> list[tuple[dt.datetime, dt.datetime]]: ...

    def create_event(self, calendar_id: str, event: EventData, request_id: str) -> str: ...

    def update_event(self, calendar_id: str, event_id: str, event: EventData) -> None: ...

    def delete_event(self, calendar_id: str, event_id: str) -> None: ...


class NullCalendar:
    """Used when a tenant has no external calendar. Nothing to sync, nothing busy."""

    name = "none"

    def busy(self, calendar_id, start, end):  # type: ignore[no-untyped-def]
        return []

    def create_event(self, calendar_id, event, request_id):  # type: ignore[no-untyped-def]
        return f"local-{request_id}"

    def update_event(self, calendar_id, event_id, event):  # type: ignore[no-untyped-def]
        return None

    def delete_event(self, calendar_id, event_id):  # type: ignore[no-untyped-def]
        return None


class MemoryCalendar(NullCalendar):
    """In-memory calendar for tests: records events and can simulate outages and staff blocks."""

    name = "memory"

    def __init__(self) -> None:
        self.events: dict[str, EventData] = {}
        self.blocks: list[tuple[dt.datetime, dt.datetime]] = []
        self.fail = False

    def busy(self, calendar_id, start, end):  # type: ignore[no-untyped-def]
        if self.fail:
            raise ExternalError("calendar down (simulated)")
        evs = [(e.start, e.end) for e in self.events.values()]
        return [(a, b) for a, b in evs + self.blocks if a < end and start < b]

    def create_event(self, calendar_id, event, request_id):  # type: ignore[no-untyped-def]
        if self.fail:
            raise ExternalError("calendar down (simulated)")
        eid = f"mem-{uuid.uuid4().hex[:10]}"
        self.events[eid] = event
        return eid

    def update_event(self, calendar_id, event_id, event):  # type: ignore[no-untyped-def]
        if self.fail:
            raise ExternalError("calendar down (simulated)")
        self.events[event_id] = event

    def delete_event(self, calendar_id, event_id):  # type: ignore[no-untyped-def]
        if self.fail:
            raise ExternalError("calendar down (simulated)")
        self.events.pop(event_id, None)


class GoogleCalendar:
    """Google Calendar REST API with a service account (share each calendar with its email)."""

    name = "google"
    BASE = "https://www.googleapis.com/calendar/v3"
    SCOPES = ["https://www.googleapis.com/auth/calendar"]

    def __init__(self, info: dict) -> None:
        from google.oauth2 import service_account

        self._creds = service_account.Credentials.from_service_account_info(info, scopes=self.SCOPES)
        self._lock = threading.Lock()

    def _headers(self) -> dict[str, str]:
        from google.auth.transport.requests import Request

        with self._lock:
            if not self._creds.valid:
                self._creds.refresh(Request())
            return {"Authorization": f"Bearer {self._creds.token}"}

    @staticmethod
    def _body(ev: EventData) -> dict:
        return {
            "summary": ev.summary,
            "description": ev.description,
            "start": {"dateTime": ev.start.isoformat(), "timeZone": ev.timezone},
            "end": {"dateTime": ev.end.isoformat(), "timeZone": ev.timezone},
        }

    def busy(self, calendar_id, start, end):  # type: ignore[no-untyped-def]
        resp = request("POST", f"{self.BASE}/freeBusy", headers=self._headers(), json={
            "timeMin": start.isoformat(), "timeMax": end.isoformat(), "items": [{"id": calendar_id}]})
        cal = resp.json().get("calendars", {}).get(calendar_id, {})
        if cal.get("errors"):
            raise ExternalError(f"freeBusy error: {cal['errors']}")
        return [(dt.datetime.fromisoformat(b["start"].replace("Z", "+00:00")),
                 dt.datetime.fromisoformat(b["end"].replace("Z", "+00:00"))) for b in cal.get("busy", [])]

    def create_event(self, calendar_id, event, request_id):  # type: ignore[no-untyped-def]
        # Google event ids: base32hex chars, 5-1024 long. Reusing the appointment id makes retries idempotent.
        event_id = request_id.replace("-", "").lower()
        body = self._body(event) | {"id": event_id}
        try:
            resp = request("POST", f"{self.BASE}/calendars/{quote(calendar_id)}/events",
                           headers=self._headers(), json=body)
            return resp.json()["id"]
        except ExternalError as exc:
            if "HTTP 409" in str(exc):  # already created by an earlier attempt
                return event_id
            raise

    def update_event(self, calendar_id, event_id, event):  # type: ignore[no-untyped-def]
        request("PATCH", f"{self.BASE}/calendars/{quote(calendar_id)}/events/{quote(event_id)}",
                headers=self._headers(), json=self._body(event))

    def delete_event(self, calendar_id, event_id):  # type: ignore[no-untyped-def]
        try:
            request("DELETE", f"{self.BASE}/calendars/{quote(calendar_id)}/events/{quote(event_id)}",
                    headers=self._headers())
        except ExternalError as exc:
            if "HTTP 404" in str(exc) or "HTTP 410" in str(exc):
                return
            raise


class CachedBusy:
    """Short cache in front of busy() lookups so availability checks stay fast (NFR-02)."""

    def __init__(self, ttl_s: float = 30.0) -> None:
        self.ttl = ttl_s
        self._data: dict[tuple, tuple[float, list]] = {}
        self._lock = threading.Lock()

    def get(self, adapter: CalendarAdapter, calendar_id: str, start: dt.datetime, end: dt.datetime,
            fresh: bool = False) -> list[tuple[dt.datetime, dt.datetime]]:
        key = (adapter.name, calendar_id, start, end)
        now = time.monotonic()
        with self._lock:
            hit = self._data.get(key)
        if hit and not fresh and now - hit[0] < self.ttl:
            return hit[1]
        val = adapter.busy(calendar_id, start, end)
        with self._lock:
            self._data[key] = (now, val)
        return val

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


busy_cache = CachedBusy()

_registry: dict[str, CalendarAdapter] = {}
_google: GoogleCalendar | None = None


def register(provider: str, adapter: CalendarAdapter) -> None:
    """Override an adapter (tests use this to install MemoryCalendar)."""
    _registry[provider] = adapter


def get_adapter(provider: str) -> CalendarAdapter:
    global _google
    if provider in _registry:
        return _registry[provider]
    if provider == "google":
        if _google is None:
            s = get_settings()
            if s.google_service_account_json:
                info = json.loads(s.google_service_account_json)
            elif s.google_service_account_file:
                with open(s.google_service_account_file, encoding="utf-8") as fh:
                    info = json.load(fh)
            else:
                raise ExternalError("Google Calendar is not configured (GOOGLE_SERVICE_ACCOUNT_FILE)")
            _google = GoogleCalendar(info)
        return _google
    return NullCalendar()
