"""V2 features: languages, walk-in queue, outbound calls, CRM sync, billing, Google OAuth, staff portal."""

import datetime as dt

import pytest
from sqlalchemy import select

from booking_service import billing, integrations, outbound
from booking_service import models as m
from booking_service.db import session_scope
from booking_service.service import ToolContext, call_tool
from tests.conftest import CALLER, CALLER2, CALLER3
from tests.integration.test_http import ADMIN

ADMIN_AUTH = ("admin", "test-admin-key-0123456789abcdef")


# --------------------------------------------------------------------------- FR-10 languages


def test_spanish_caller_gets_spanish_texts(tool, update_tenant, drain, fakes):
    update_tenant(languages=["en", "es", "ar", "ur"])
    tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Ana Pérez", language="es")
    drain()
    body = fakes["sms"][0]["body"]
    assert "está reservada" in body and "martes 8 de diciembre a las 10:00" in body


def test_language_not_offered_falls_back_to_english(tool, drain, fakes):
    tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Ana", language="es")
    drain()
    assert "is booked" in fakes["sms"][0]["body"]  # demo-dental only offers English


def test_prompt_mentions_languages(update_tenant):
    from booking_service.prompts import build_system_prompt
    from booking_service.tenant_config import get_config

    update_tenant(languages=["en", "ur"])
    with session_scope() as s:
        p = build_system_prompt(get_config(s, "demo-dental"), "voice")
    assert "If the caller speaks Urdu, switch" in p


def test_invalid_language_rejected():
    from pydantic import ValidationError

    from booking_service.tenant_config import TenantConfig

    with pytest.raises(ValidationError, match="languages"):
        TenantConfig.model_validate({"id": "x-y", "name": "X", "timezone": "UTC", "greeting": "Hi",
                                     "hours": {"mon": [["09:00", "17:00"]]}, "languages": ["fr"],
                                     "services": [{"id": "a", "name": "A", "duration_minutes": 30}]})


# --------------------------------------------------------------------------- FR-23 walk-in queue


def test_walk_in_queue(tool, ctx, update_tenant, drain, fakes):
    update_tenant(walk_in_queue={"enabled": True, "avg_minutes_per_customer": 15, "notify_at_position": 1})
    a = tool("join_queue", caller_name="Jane Doe")
    b = tool("join_queue", _ctx=ctx(session="c2", phone=CALLER2), caller_name="Bob Smith")
    assert (a["position"], a["expected_wait_minutes"]) == (1, 0)
    assert (b["position"], b["expected_wait_minutes"]) == (2, 15)
    assert tool("join_queue", caller_name="Jane Doe")["already_in_queue"] is True
    assert tool("queue_status", _ctx=ctx(session="c3", phone=CALLER3))["people_waiting"] == 2
    from booking_service.service import queue_mark

    queue_mark("demo-dental", a["queue_entry_id"], "served")
    assert tool("queue_status", _ctx=ctx(session="c2", phone=CALLER2))["position"] == 1
    drain()
    assert any(x["to"] == CALLER2 and "nearly up" in x["body"] for x in fakes["sms"])
    assert tool("leave_queue", _ctx=ctx(session="c2", phone=CALLER2))["status"] == "ok"


def test_queue_disabled_and_closed(tool, update_tenant, clock):
    assert tool("join_queue", caller_name="Jane")["status"] == "queue_not_available"
    update_tenant(walk_in_queue={"enabled": True})
    clock.set(dt.datetime(2026, 12, 7, 20, 0, tzinfo=dt.UTC))
    assert tool("join_queue", caller_name="Jane")["status"] == "queue_closed"


# --------------------------------------------------------------------------- FR-28 outbound calls


def _outbound(update_tenant, **extra):
    update_tenant(outbound={"enabled": True, "phone_number_id": "pn-1", "reminder_calls_hours_before": [24],
                            "recall_campaigns": [{"id": "checkup-6m", "service": "checkup", "months_since_last": 6}]}
                  | extra)


def test_reminder_call_is_planned_and_placed_from_template(tool, update_tenant, clock, fakes):
    tool("book_appointment", service="Check-up", start="2026-12-08T14:00", caller_name="Jane Doe")
    _outbound(update_tenant)
    clock.set(dt.datetime(2026, 12, 7, 15, 0, tzinfo=dt.UTC))  # 23h before, Monday afternoon
    assert outbound.run(["demo-dental"]) == 1
    assert outbound.run(["demo-dental"]) == 0  # deduplicated
    call = fakes["voice"].calls[0]
    assert call["to"] == CALLER
    opening = call["assistant"]["firstMessage"]
    assert opening.startswith("Hello Jane, this is Sam from Bright Smile Dental") and "Tuesday 8 December at 2 PM" in opening
    assert "This call is recorded" in opening
    tools = [t.get("function", {}).get("name") for t in call["assistant"]["model"]["tools"]]
    assert "opt_out_of_calls" in tools
    with session_scope() as s:
        c = s.get(m.Call, call["id"])
        assert c.direction == "outbound" and c.purpose == "reminder"


def test_no_calls_outside_calling_hours_or_after_opt_out(tool, update_tenant, clock, fakes):
    tool("book_appointment", service="Check-up", start="2026-12-08T09:00", caller_name="Jane Doe")
    _outbound(update_tenant)
    clock.set(dt.datetime(2026, 12, 7, 20, 30, tzinfo=dt.UTC))  # 20:30 local: outside 09:00-19:00
    assert outbound.run(["demo-dental"]) == 0
    ctx = ToolContext(tenant_id="demo-dental", channel="voice", session_id="x", caller_phone=CALLER)
    assert call_tool(ctx, "opt_out_of_calls", {})["status"] == "ok"
    clock.set(dt.datetime(2026, 12, 8, 7, 0, tzinfo=dt.UTC))  # 07:00 on Tuesday: still outside
    assert outbound.run(["demo-dental"]) == 0
    with session_scope() as s:
        assert {o.status for o in s.scalars(select(m.OutboundCall))} <= {"skipped"}
    assert fakes["voice"].calls == []


def test_recall_campaign_and_no_answer_retry(tool, update_tenant, clock, fakes, client):
    tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe")
    clock.set(dt.datetime(2027, 7, 6, 10, 0, tzinfo=dt.UTC))  # 7 months later, Tuesday 11:00 BST
    from booking_service import scheduler

    scheduler.complete_past()
    _outbound(update_tenant, reminder_calls_hours_before=[])
    assert outbound.run(["demo-dental"]) == 1
    call = fakes["voice"].calls[0]
    assert "It's been a while since your last checkup" in call["assistant"]["firstMessage"]
    client.post("/voice/vapi/demo-dental", headers={"X-Vapi-Secret": "test-vapi-secret"}, json={"message": {
        "type": "end-of-call-report", "endedReason": "customer-did-not-answer", "call": {"id": call["id"]},
        "startedAt": "2027-07-06T10:00:00Z", "endedAt": "2027-07-06T10:00:30Z"}})
    with session_scope() as s:
        oc = s.scalar(select(m.OutboundCall))
        assert oc.status == "queued" and oc.attempts == 1
    clock.advance(hours=3)
    assert outbound.run(["demo-dental"]) == 1  # second and last attempt


# --------------------------------------------------------------------------- FR-37 CRM sync


def test_crm_webhook_receives_signed_events(tool, update_tenant, drain, monkeypatch, client):
    update_tenant(crm={"provider": "webhook", "url": "https://crm.example/hook"})
    sent = []
    from booking_service import integrations as integ

    monkeypatch.setattr(integ, "request", lambda method, url, **kw: sent.append((method, url, kw)))
    a = tool("book_appointment", service="Check-up", start="2026-12-10T10:00", caller_name="Jane Doe")
    tool("cancel_appointment", appointment_id=a["appointment_id"])
    drain()
    kinds = [kw["headers"]["X-Event-Kind"] for _, _, kw in sent]
    assert kinds == ["appointment.booked", "appointment.cancelled"]
    assert b'"phone": "+447911123456"' in sent[0][2]["content"]


def test_crm_failure_retries_with_backoff(tool, update_tenant, drain, clock):
    update_tenant(crm={"provider": "webhook", "url": "https://crm.example/hook"})

    class Down:
        def deliver(self, *a):
            raise RuntimeError("503")

    integrations.register("webhook", Down())
    tool("book_appointment", service="Check-up", start="2026-12-10T10:00", caller_name="Jane Doe")
    for _ in range(7):
        drain()
        clock.advance(hours=2)
    with session_scope() as s:
        ev = s.scalar(select(m.IntegrationEvent))
        assert ev.status == "failed" and ev.attempts == 6
        assert s.scalar(select(m.Alert).where(m.Alert.kind == "crm_failed")) is not None


def test_hubspot_adapter_upserts_contact_and_note(monkeypatch, tool, update_tenant):
    from booking_service import crypto
    from booking_service.settings import get_settings

    monkeypatch.setattr(get_settings(), "credentials_key", "x7wP0P1Gq7cM8yH5bXkz3v6WbH8sYp2mJq2Q9nUo7lE=")
    update_tenant(crm={"provider": "hubspot"})
    with session_scope() as s:
        crypto.store(s, "demo-dental", "hubspot_token", "pat-123456789")
    seen = []

    class R:
        def __init__(self, data):
            self._d = data

        def json(self):
            return self._d

    def fake(method, url, **kw):
        seen.append((method, url, kw))
        return R({"results": []} if url.endswith("/search") else {"id": "555"})

    monkeypatch.setattr(integrations, "request", fake)
    tool("book_appointment", service="Check-up", start="2026-12-10T10:00", caller_name="Jane Doe")
    integrations.drain()
    urls = [u.rsplit("/", 2)[-2:] for _, u, _ in seen]
    assert urls == [["contacts", "search"], ["objects", "contacts"], ["objects", "notes"]]
    assert seen[0][2]["headers"]["Authorization"] == "Bearer pat-123456789"
    assert seen[1][2]["json"]["properties"] == {"firstname": "Jane", "lastname": "Doe", "phone": CALLER}


# --------------------------------------------------------------------------- FR-38 billing


def test_billing_report(update_tenant, client):
    update_tenant(plan={"monthly_fee": 199, "included_minutes": 10, "overage_per_minute": 0.5, "sms_price": 0.05})
    with session_scope() as s:
        s.add(m.Call(id="b1", tenant_id="demo-dental", channel="voice", duration_s=15 * 60, cost=1.2,
                     started_at=dt.datetime(2026, 12, 3, tzinfo=dt.UTC)))
    u = billing.usage("demo-dental", "2026-12")
    assert (u["voice_minutes"], u["overage_minutes"], u["invoice_amount"]) == (15.0, 5.0, 201.5)
    assert u["cost_per_minute"] == 0.08 and u["margin"] == 200.3
    csv = client.get("/admin/billing.csv?month=2026-12", headers=ADMIN)
    assert csv.status_code == 200 and "invoice_amount" in csv.text.splitlines()[0]
    assert client.get("/admin/billing?month=bad", headers=ADMIN).status_code == 422


# --------------------------------------------------------------------------- section 5.2 Google OAuth per tenant


def test_google_oauth_connect_and_callback(client, monkeypatch, update_tenant):
    from booking_service import oauth
    from booking_service.adapters import calendar as cal
    from booking_service.settings import get_settings

    s = get_settings()
    assert client.get("/admin/tenants/demo-dental/google/connect", headers=ADMIN).status_code == 400
    monkeypatch.setattr(s, "google_oauth_client_id", "cid")
    monkeypatch.setattr(s, "google_oauth_client_secret", "csecret")
    monkeypatch.setattr(s, "credentials_key", "x7wP0P1Gq7cM8yH5bXkz3v6WbH8sYp2mJq2Q9nUo7lE=")
    r = client.get("/admin/tenants/demo-dental/google/connect", headers=ADMIN).json()
    assert "accounts.google.com" in r["auth_url"] and "access_type=offline" in r["auth_url"]
    state = r["auth_url"].split("state=")[1]

    class R:
        def json(self):
            return {"refresh_token": "1//refresh"}

    monkeypatch.setattr(oauth, "request", lambda *a, **k: R())
    from urllib.parse import unquote

    ok = client.get(f"/oauth/google/callback?state={unquote(state)}&code=abc")
    assert ok.status_code == 200 and "connected" in ok.text
    assert client.get("/oauth/google/callback?state=forged.sig&code=abc").status_code == 400
    cal._registry.clear()  # use the real adapter selection
    update_tenant(calendar={"provider": "google", "calendar_id": "primary"})
    with session_scope() as sess:
        adapter = cal.get_adapter("google", "demo-dental", sess)
    assert isinstance(adapter, cal.GoogleCalendar) and adapter._creds.refresh_token == "1//refresh"


# --------------------------------------------------------------------------- staff portal


def test_portal_staff_actions(client, tool, clock):
    a = tool("book_appointment", service="Check-up", start="2026-12-07T15:00", caller_name="Jane Doe")
    me = client.get("/api/v1/portal/me", auth=ADMIN_AUTH).json()
    assert me["role"] == "admin" and len(me["tenants"]) == 2
    # Staff may cancel inside the 24h cut-off that applies to callers.
    r = client.post(f"/api/v1/portal/tenants/demo-dental/appointments/{a['appointment_id']}/cancel", auth=ADMIN_AUTH)
    assert r.json()["status"] == "ok"
    # Staff may squeeze someone in at short notice, but double-booking protection still applies.
    body = {"service": "Check-up", "start": "2026-12-07T09:30", "caller_name": "Walk In", "caller_phone": CALLER2}
    assert client.post("/api/v1/portal/tenants/demo-dental/appointments", json=body, auth=ADMIN_AUTH).json()["status"] == "ok"
    b = client.post("/api/v1/portal/tenants/demo-dental/appointments", json=body | {"caller_phone": CALLER3,
                                                                                     "provider": "Dr Patel"},
                    auth=ADMIN_AUTH).json()
    assert b["status"] in ("ok", "slot_taken")
    appts = client.get("/api/v1/portal/tenants/demo-dental/appointments?scope=all", auth=ADMIN_AUTH).json()
    walk = next(x for x in appts if x["caller_name"] == "Walk In")
    assert client.post(f"/api/v1/portal/tenants/demo-dental/appointments/{walk['id']}/status",
                       json={"status": "no_show"}, auth=ADMIN_AUTH).status_code == 409  # not started yet
    clock.advance(hours=2)
    assert client.post(f"/api/v1/portal/tenants/demo-dental/appointments/{walk['id']}/status",
                       json={"status": "no_show"}, auth=ADMIN_AUTH).json()["status"] == "ok"
    ov = client.get("/api/v1/portal/tenants/demo-dental/overview", auth=ADMIN_AUTH).json()
    assert ov["stats"]["no_shows"] == 1 and ov["usage"]["month"] == "2026-12"
    ts = client.get("/api/v1/portal/tenants/demo-dental/timeseries?days=7", auth=ADMIN_AUTH).json()
    assert len(ts) == 7 and sum(d["bookings"] for d in ts) >= 2
    audit = client.get("/api/v1/portal/tenants/demo-dental/audit", auth=ADMIN_AUTH).json()
    assert any(x["actor"] == "staff:admin" and x["action"] == "appointment_no_show" for x in audit)


def test_portal_owner_scope(client, tool):
    client.post("/admin/tenants/demo-dental/dashboard-password", json={"password": "owner-password-123"}, headers=ADMIN)
    owner = ("demo-dental", "owner-password-123")
    assert [t["id"] for t in client.get("/api/v1/portal/me", auth=owner).json()["tenants"]] == ["demo-dental"]
    assert client.get("/api/v1/portal/tenants/demo-plumbing/appointments", auth=owner).status_code == 403
    cfg = client.get("/api/v1/portal/tenants/demo-dental/config", auth=owner).json()
    assert client.put("/api/v1/portal/tenants/demo-dental/config", json=cfg, auth=owner).status_code == 403
    cfg["assistant_name"] = "Robin"
    assert client.put("/api/v1/portal/tenants/demo-dental/config", json=cfg, auth=ADMIN_AUTH).json()["status"] == "ok"
    for path in ("calls", "messages", "notifications", "queue", "waitlist", "callers", "outbound-calls"):
        assert client.get(f"/api/v1/portal/tenants/demo-dental/{path}", auth=owner).status_code == 200, path
    av = client.get("/api/v1/portal/tenants/demo-dental/availability?service=checkup&date=2026-12-08", auth=owner).json()
    assert av["status"] == "ok"


def test_chat_info_endpoint(client):
    info = client.get("/api/v1/chat/demo-dental/info").json()
    assert info["name"] == "Bright Smile Dental" and info["languages"] == ["en"]
