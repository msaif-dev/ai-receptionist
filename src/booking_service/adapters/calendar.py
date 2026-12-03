"""Calendar adapters. Postgres is the source of truth; the calendar is a synchronised copy.

* Per-tenant Google OAuth (the business connects its own Google account), falling back to a
  shared service account that each calendar is shared with (section 5.2).
* Busy lookups only count events *not* created by this system: our own bookings are already
  in the database, and in a calendar shared by several providers they must not block everyone.
* Busy lookups during a call use a short timeout and no retries, so a slow calendar can never
  push a tool call past the voice platform's timeout (NFR-02, NFR-09).
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote

from booking_service.adapters.http import ExternalError, request
from booking_service.settings import get_settings

log = logging.getLogger(__name__)

OWN_EVENT_MARK = "ai_receptionist"
BUSY_TIMEOUT_S = 1.5


@dataclass
class EventData:
    summary: str
    description: str
    start: dt.datetime
    end: dt.datetime
    timezone: str


class CalendarAdapter(Protocol):
    name: str

    def busy(self, calendar_id: str, start: dt.datetime, end: dt.datetime,
             timeout: float | None = None) -> list[tuple[dt.datetime, dt.datetime]]: ...

    def create_event(self, calendar_id: str, event: EventData, request_id: str) -> str: ...

    def update_event(self, calendar_id: str, event_id: str, event: EventData) -> None: ...

    def delete_event(self, calendar_id: str, event_id: str) -> None: ...


class NullCalendar:
    """Used when a tenant has no external calendar. Nothing to sync, nothing busy."""

    name = "none"

    def busy(self, calendar_id, start, end, timeout=None):  # type: ignore[no-untyped-def]
        return []

    def create_event(self, calendar_id, event, request_id):  # type: ignore[no-untyped-def]
        return f"local-{request_id}"

    def update_event(self, calendar_id, event_id, event):  # type: ignore[no-untyped-def]
        return None

    def delete_event(self, calendar_id, event_id):  # type: ignore[no-untyped-def]
        return None


class MemoryCalendar(NullCalendar):
    """In-memory calendar for tests: records our events, holds staff blocks, can simulate outages."""

    name = "memory"

    def __init__(self) -> None:
        self.events: dict[str, EventData] = {}
        self.blocks: list[tuple[dt.datetime, dt.datetime]] = []
        self.fail = False
        self.delay_s = 0.0

    def _check(self) -> None:
        if self.delay_s:
            time.sleep(self.delay_s)
        if self.fail:
            raise ExternalError("calendar down (simulated)")

    def busy(self, calendar_id, start, end, timeout=None):  # type: ignore[no-untyped-def]
        self._check()
        return [(a, b) for a, b in self.blocks if a < end and start < b]  # our own events are excluded

    def create_event(self, calendar_id, event, request_id):  # type: ignore[no-untyped-def]
        self._check()
        eid = f"mem-{uuid.uuid4().hex[:10]}"
        self.events[eid] = event
        return eid

    def update_event(self, calendar_id, event_id, event):  # type: ignore[no-untyped-def]
        self._check()
        self.events[event_id] = event

    def delete_event(self, calendar_id, event_id):  # type: ignore[no-untyped-def]
        self._check()
        self.events.pop(event_id, None)


def _parse(v: dict[str, Any]) -> dt.datetime | None:
    if "dateTime" in v:
        return dt.datetime.fromisoformat(v["dateTime"].replace("Z", "+00:00")).astimezone(dt.UTC)
    if "date" in v:  # all-day event: blocks the whole day in UTC terms
        return dt.datetime.fromisoformat(v["date"]).replace(tzinfo=dt.UTC)
    return None


class GoogleCalendar:
    """Google Calendar REST API with either OAuth user credentials or a service account."""

    name = "google"
    BASE = "https://www.googleapis.com/calendar/v3"
    SCOPES = ["https://www.googleapis.com/auth/calendar"]

    def __init__(self, creds: Any) -> None:
        self._creds = creds
        self._lock = threading.Lock()

    @classmethod
    def from_service_account(cls, info: dict) -> GoogleCalendar:
        from google.oauth2 import service_account

        return cls(service_account.Credentials.from_service_account_info(info, scopes=cls.SCOPES))

    @classmethod
    def from_oauth(cls, refresh_token: str) -> GoogleCalendar:
        from google.oauth2.credentials import Credentials

        s = get_settings()
        return cls(Credentials(token=None, refresh_token=refresh_token, client_id=s.google_oauth_client_id,
                               client_secret=s.google_oauth_client_secret,
                               token_uri="https://oauth2.googleapis.com/token", scopes=cls.SCOPES))

    def _headers(self) -> dict[str, str]:
        from google.auth.transport.requests import Request

        with self._lock:
            if not self._creds.valid:
                self._creds.refresh(Request())
            return {"Authorization": f"Bearer {self._creds.token}"}

    @staticmethod
    def _body(ev: EventData, appointment_id: str | None = None) -> dict:
        body: dict[str, Any] = {
            "summary": ev.summary,
            "description": ev.description,
            "start": {"dateTime": ev.start.isoformat(), "timeZone": ev.timezone},
            "end": {"dateTime": ev.end.isoformat(), "timeZone": ev.timezone},
        }
        if appointment_id:
            body["extendedProperties"] = {"private": {OWN_EVENT_MARK: "1", "appointment_id": appointment_id}}
        return body

    def busy(self, calendar_id, start, end, timeout=None):  # type: ignore[no-untyped-def]
        """Busy ranges from events not created by us (staff blocks, other bookings)."""
        params = {"timeMin": start.isoformat(), "timeMax": end.isoformat(), "singleEvents": "true",
                  "maxResults": "250", "fields": "items(id,status,transparency,start,end,extendedProperties)"}
        kw: dict[str, Any] = {"retries": 0, "timeout": timeout} if timeout else {}
        resp = request("GET", f"{self.BASE}/calendars/{quote(calendar_id)}/events", headers=self._headers(),
                       params=params, **kw)
        out = []
        for item in resp.json().get("items", []):
            if item.get("status") == "cancelled" or item.get("transparency") == "transparent":
                continue
            if (item.get("extendedProperties") or {}).get("private", {}).get(OWN_EVENT_MARK):
                continue
            a, b = _parse(item.get("start", {})), _parse(item.get("end", {}))
            if a and b:
                out.append((a, b))
        return out

    def create_event(self, calendar_id, event, request_id):  # type: ignore[no-untyped-def]
        # Google event ids: base32hex chars, 5-1024 long. Reusing the appointment id makes retries idempotent.
        event_id = request_id.replace("-", "").lower()
        body = self._body(event, request_id) | {"id": event_id}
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
            fresh: bool = False, timeout: float | None = BUSY_TIMEOUT_S) -> list[tuple[dt.datetime, dt.datetime]]:
        key = (adapter.name, id(adapter), calendar_id, start, end)
        now = time.monotonic()
        with self._lock:
            hit = self._data.get(key)
        if hit and not fresh and now - hit[0] < self.ttl:
            return hit[1]
        val = adapter.busy(calendar_id, start, end, timeout=timeout)
        with self._lock:
            self._data[key] = (now, val)
        return val

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


busy_cache = CachedBusy()

_registry: dict[str, CalendarAdapter] = {}
_service_account: GoogleCalendar | None = None
_oauth: dict[str, tuple[str, GoogleCalendar]] = {}
_lock = threading.Lock()


def register(provider: str, adapter: CalendarAdapter) -> None:
    """Override an adapter (tests use this to install MemoryCalendar)."""
    _registry[provider] = adapter


def forget_tenant(tenant_id: str) -> None:
    with _lock:
        _oauth.pop(tenant_id, None)


def get_adapter(provider: str, tenant_id: str | None = None, session: Any = None) -> CalendarAdapter:
    """The calendar adapter for a tenant: its own Google OAuth connection if it has one,
    otherwise the shared service account."""
    global _service_account
    if provider in _registry:
        return _registry[provider]
    if provider != "google":
        return NullCalendar()
    if tenant_id and session is not None:
        from booking_service import crypto

        try:
            token = crypto.load(session, tenant_id, "google_oauth")
        except crypto.CredentialsError as exc:
            log.warning("cannot read Google OAuth credential for %s: %s", tenant_id, exc)
            token = None
        if token:
            with _lock:
                hit = _oauth.get(tenant_id)
                if hit is None or hit[0] != token:
                    _oauth[tenant_id] = (token, GoogleCalendar.from_oauth(token))
                return _oauth[tenant_id][1]
    with _lock:
        if _service_account is None:
            s = get_settings()
            if s.google_service_account_json:
                info = json.loads(s.google_service_account_json)
            elif s.google_service_account_file:
                with open(s.google_service_account_file, encoding="utf-8") as fh:
                    info = json.load(fh)
            else:
                raise ExternalError("Google Calendar is not connected for this tenant and no service account "
                                    "is configured (GOOGLE_SERVICE_ACCOUNT_FILE)")
            _service_account = GoogleCalendar.from_service_account(info)
        return _service_account
