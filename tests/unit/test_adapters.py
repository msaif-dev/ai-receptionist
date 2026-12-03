"""Vendor adapters against mocked HTTP: timeouts, retries with backoff (NFR-09), payload shapes."""

import datetime as dt

import httpx
import pytest

from booking_service.adapters import calendar as cal
from booking_service.adapters import http as h
from booking_service.adapters import messaging


@pytest.fixture(autouse=True)
def real_adapters(fakes):
    """These tests exercise the real adapters, not the fakes installed by conftest."""
    messaging._overrides.clear()
    cal._registry.clear()


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(h.time, "sleep", lambda s: None)


def _fake(monkeypatch, responses):
    seen = []

    def fake_request(method, url, timeout=None, **kw):
        seen.append({"method": method, "url": url, "timeout": timeout, **kw})
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return httpx.Response(r[0], json=r[1] if len(r) > 1 else {}, request=httpx.Request(method, url))

    monkeypatch.setattr(h.httpx, "request", fake_request)
    return seen


def test_retries_then_succeeds(monkeypatch, no_sleep):
    seen = _fake(monkeypatch, [httpx.ConnectTimeout("t"), (503,), (200, {"ok": 1})])
    assert h.request("GET", "https://x").json() == {"ok": 1}
    assert len(seen) == 3 and seen[0]["timeout"] == 5.0  # 5 s timeout, 2 retries


def test_gives_up_after_two_retries(monkeypatch, no_sleep):
    seen = _fake(monkeypatch, [httpx.ReadTimeout("t")] * 3)
    with pytest.raises(h.ExternalError, match="after 3 attempts"):
        h.request("GET", "https://x")
    assert len(seen) == 3


def test_client_errors_not_retried(monkeypatch, no_sleep):
    seen = _fake(monkeypatch, [(400, {"e": 1})])
    with pytest.raises(h.ExternalError, match="HTTP 400"):
        h.request("POST", "https://x")
    assert len(seen) == 1


def test_twilio_sender_payload(monkeypatch):
    from booking_service.settings import get_settings

    s = get_settings()
    monkeypatch.setattr(s, "twilio_account_sid", "AC123")
    monkeypatch.setattr(s, "twilio_auth_token", "tok")
    monkeypatch.setattr(s, "twilio_from_number", "+442079460199")
    seen = _fake(monkeypatch, [(201, {"sid": "SM1"}), (201, {"sid": "SM2"})])
    assert isinstance(messaging.get_sender("sms"), messaging.TwilioSender)
    res = messaging.get_sender("sms").send("+447911123456", "hi")
    assert res.status == "sent" and res.provider_id == "SM1"
    assert seen[0]["url"].endswith("/Accounts/AC123/Messages.json")
    assert seen[0]["data"] == {"To": "+447911123456", "From": "+442079460199", "Body": "hi"}
    messaging.TwilioSender(whatsapp=True).send("+447911123456", "hi", from_="+442079460155")
    assert seen[1]["data"]["To"] == "whatsapp:+447911123456" and seen[1]["data"]["From"] == "whatsapp:+442079460155"


def test_smtp_sender(monkeypatch):
    from booking_service.settings import get_settings

    monkeypatch.setattr(get_settings(), "smtp_host", "smtp.example.com")
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            sent.append(("connect", host, port))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            sent.append(("tls",))

        def login(self, u, p):
            sent.append(("login", u))

        def send_message(self, msg):
            sent.append(("send", msg["To"], msg["Subject"]))

    monkeypatch.setattr(messaging.smtplib, "SMTP", FakeSMTP)
    assert isinstance(messaging.get_sender("email"), messaging.SmtpSender)
    messaging.get_sender("email").send("a@example.com", "body", "Subj")
    assert ("send", "a@example.com", "Subj") in sent and ("tls",) in sent


def test_simulated_when_unconfigured():
    messaging._overrides.clear()
    assert isinstance(messaging.get_sender("sms"), messaging.SimulatedSender)
    assert messaging.get_sender("sms").send("+1", "x").status == "simulated"
    with pytest.raises(ValueError):
        messaging.get_sender("pigeon")


class _Creds:
    valid = True
    token = "tkn"


def test_google_calendar_adapter(monkeypatch, no_sleep):
    g = cal.GoogleCalendar.__new__(cal.GoogleCalendar)
    g._creds = _Creds()
    import threading

    g._lock = threading.Lock()
    start = dt.datetime(2026, 12, 8, 10, 0, tzinfo=dt.UTC)
    seen = _fake(monkeypatch, [
        (200, {"items": [
            {"id": "staff1", "start": {"dateTime": "2026-12-08T10:00:00Z"}, "end": {"dateTime": "2026-12-08T11:00:00Z"}},
            {"id": "ours", "start": {"dateTime": "2026-12-08T12:00:00Z"}, "end": {"dateTime": "2026-12-08T13:00:00Z"},
             "extendedProperties": {"private": {"ai_receptionist": "1"}}},
            {"id": "free", "transparency": "transparent", "start": {"dateTime": "2026-12-08T14:00:00Z"},
             "end": {"dateTime": "2026-12-08T15:00:00Z"}},
        ]}),
        (200, {"id": "abc123"}),
        (409, {"error": "duplicate"}),
        (200, {}),
        (404, {}),
    ])
    busy = g.busy("c@x", start, start + dt.timedelta(hours=8), timeout=1.5)
    assert busy == [(start, start + dt.timedelta(hours=1))]  # our own and "free" events don't block
    assert seen[0]["timeout"] == 1.5 and seen[0]["method"] == "GET"
    ev = cal.EventData("Check-up - Jane", "d", start, start + dt.timedelta(minutes=30), "Europe/London")
    assert g.create_event("c@x", ev, "ab-12") == "abc123"
    assert seen[1]["json"]["id"] == "ab12" and seen[1]["headers"]["Authorization"] == "Bearer tkn"
    assert seen[1]["json"]["extendedProperties"]["private"]["ai_receptionist"] == "1"
    assert g.create_event("c@x", ev, "ab-12") == "ab12"  # retried create is idempotent
    g.update_event("c@x", "ab12", ev)
    g.delete_event("c@x", "gone")  # already deleted is fine


def test_calendar_registry_and_cache():
    assert isinstance(cal.get_adapter("none"), cal.NullCalendar)
    with pytest.raises(h.ExternalError):
        cal.get_adapter("google")  # no service account configured in tests
    mem = cal.MemoryCalendar()
    cache = cal.CachedBusy(ttl_s=60)
    t = dt.datetime(2026, 12, 8, tzinfo=dt.UTC)
    assert cache.get(mem, "c", t, t + dt.timedelta(days=1)) == []
    mem.blocks.append((t, t + dt.timedelta(hours=1)))
    assert cache.get(mem, "c", t, t + dt.timedelta(days=1)) == []  # cached
    assert cache.get(mem, "c", t, t + dt.timedelta(days=1), fresh=True) == mem.blocks
