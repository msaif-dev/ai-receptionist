"""HTTP layer: auth, tools API, admin API, Vapi webhooks, Twilio webhooks, dashboard."""

import base64
import datetime as dt
import json
import time

from sqlalchemy import select

from booking_service import models as m
from booking_service.db import session_scope
from booking_service.security import sign, twilio_signature
from tests.conftest import CALLER, CALLER2

ADMIN = {"X-Admin-Key": "test-admin-key-0123456789abcdef"}
VAPI = {"X-Vapi-Secret": "test-vapi-secret"}


def vapi(client, message, tenant=None, headers=VAPI):
    url = "/voice/vapi" + (f"/{tenant}" if tenant else "")
    return client.post(url, json={"message": message}, headers=headers)


def new_key(client, tenant="demo-dental"):
    r = client.post(f"/admin/tenants/{tenant}/api-keys", json={"label": "t"}, headers=ADMIN)
    assert r.status_code == 200
    return r.json()["api_key"]


def test_health_ready(client):
    assert client.get("/health").json()["status"] == "ok"
    assert client.get("/ready").json()["status"] == "ready"


def test_admin_requires_key(client):
    assert client.get("/admin/tenants").status_code == 401
    assert client.get("/admin/tenants", headers={"X-Admin-Key": "wrong"}).status_code == 401
    ids = [t["id"] for t in client.get("/admin/tenants", headers=ADMIN).json()]
    assert ids == ["demo-dental", "demo-plumbing"]


def test_tools_api_key_auth_and_tenant_scoping(client):
    assert client.post("/api/v1/tools/check_availability", json={}).status_code == 401
    assert client.post("/api/v1/tools/check_availability", json={}, headers={"X-API-Key": "rk_bad"}).status_code == 401
    key = new_key(client, "demo-plumbing")
    r = client.post("/api/v1/tools/check_availability", json={"service": "drain", "date": "2026-12-08",
                                                               "tenant_id": "demo-dental"}, headers={"X-API-Key": key})
    assert r.status_code == 200 and r.json()["service"] == "Drain cleaning"  # tenant from the key, not the body
    assert client.post("/api/v1/tools/nope", json={}, headers={"X-API-Key": key}).status_code == 404
    assert client.get("/api/v1/tools", headers={"X-API-Key": key}).json()["tenant_id"] == "demo-plumbing"


def test_tools_api_idempotency_key(client):
    key = new_key(client)
    body = {"service": "Check-up", "start": "2026-12-08T10:00", "caller_name": "Jane Doe", "caller_phone": CALLER}
    h = {"X-API-Key": key, "Idempotency-Key": "abc-1"}
    a = client.post("/api/v1/tools/book_appointment", json=body, headers=h).json()
    b = client.post("/api/v1/tools/book_appointment", json=body, headers=h).json()
    assert a["appointment_id"] == b["appointment_id"] and b["replayed"]


def test_request_signing(client):
    key = new_key(client)
    secret = client.post("/admin/tenants/demo-dental/signing-secret", json={"enabled": True},
                         headers=ADMIN).json()["signing_secret"]
    body = json.dumps({"topic": "parking"}).encode()
    url = "/api/v1/tools/get_business_info"
    assert client.post(url, content=body, headers={"X-API-Key": key}).status_code == 401
    ts = str(int(time.time()))
    bad = {"X-API-Key": key, "X-Timestamp": ts, "X-Signature": "0" * 64, "Content-Type": "application/json"}
    assert client.post(url, content=body, headers=bad).status_code == 401
    old = str(int(time.time()) - 3600)
    stale = {"X-API-Key": key, "X-Timestamp": old, "X-Signature": sign(secret, old, body)}
    assert client.post(url, content=body, headers=stale).status_code == 401
    good = {"X-API-Key": key, "X-Timestamp": ts, "X-Signature": sign(secret, ts, body), "Content-Type": "application/json"}
    assert client.post(url, content=body, headers=good).json()["status"] == "ok"


def test_admin_edit_config_without_redeploy(client):
    cfg = client.get("/admin/tenants/demo-dental", headers=ADMIN).json()
    cfg["services"].append({"id": "implant", "name": "Implant consultation", "duration_minutes": 40})
    cfg["greeting"] = "Hello from the new greeting. How can I help you today?"
    assert client.put("/admin/tenants/demo-dental", json=cfg, headers=ADMIN).status_code == 200
    key = new_key(client)
    r = client.post("/api/v1/tools/check_availability", json={"service": "implant", "date": "2026-12-08"},
                    headers={"X-API-Key": key}).json()
    assert r["service"] == "Implant consultation"
    bad = dict(cfg, timezone="Nowhere/Land")
    assert client.put("/admin/tenants/demo-dental", json=bad, headers=ADMIN).status_code == 422
    clash = dict(cfg, phone_number="+12125550170")
    assert client.put("/admin/tenants/demo-dental", json=clash, headers=ADMIN).status_code == 409
    # Restart must not overwrite admin edits with YAML.
    from booking_service.db import session_scope as ss
    from booking_service.tenant_config import sync_from_dir

    with ss() as s:
        assert sync_from_dir(s, "tenants") == []
    assert "new greeting" in client.get("/admin/tenants/demo-dental", headers=ADMIN).json()["greeting"]


def test_onboard_new_tenant_via_admin_api(client):
    new = client.get("/admin/tenants/demo-dental", headers=ADMIN).json()
    new.update(id="third-clinic", name="Third Clinic", phone_number="+442079460900", timezone="Europe/Dublin",
               region="IE")
    assert client.put("/admin/tenants/third-clinic", json=new, headers=ADMIN).status_code == 200
    assert client.post("/admin/tenants/third-clinic/dashboard-password", json={"password": "a-long-password-1"},
                       headers=ADMIN).status_code == 200
    r = client.get("/dashboard/t/third-clinic", auth=("third-clinic", "a-long-password-1"))
    assert r.status_code == 200 and "Third Clinic" in r.text


# ------------------------------------------------------------------ Vapi


def test_vapi_rejects_unsigned(client):
    assert vapi(client, {"type": "assistant-request"}, headers={}).status_code == 401
    assert vapi(client, {"type": "assistant-request"}, headers={"X-Vapi-Secret": "nope"}).status_code == 401
    assert client.post("/voice/vapi", json={"message": {"type": "status-update"}},
                       headers={"Authorization": "Bearer test-vapi-secret"}).status_code == 200


def test_vapi_hmac(client, monkeypatch):
    from booking_service.settings import get_settings

    monkeypatch.setattr(get_settings(), "vapi_hmac_secret", "hmac-secret")
    monkeypatch.setattr(get_settings(), "vapi_secret", "")
    body = json.dumps({"message": {"type": "status-update"}}).encode()
    ts = str(int(time.time() * 1000))
    h = {"x-timestamp": ts, "x-signature": sign("hmac-secret", ts, body), "content-type": "application/json"}
    assert client.post("/voice/vapi", content=body, headers=h).status_code == 200
    h["x-signature"] = "bad"
    assert client.post("/voice/vapi", content=body, headers=h).status_code == 401


def test_assistant_request_builds_tenant_assistant(client):
    r = vapi(client, {"type": "assistant-request", "call": {"id": "call-a1", "customer": {"number": CALLER}},
                      "phoneNumber": {"number": "+442079460100"}})
    a = r.json()["assistant"]
    assert a["firstMessage"].startswith("This call is recorded") and "Bright Smile Dental" in a["firstMessage"]
    assert "AI assistant" in a["firstMessage"]
    assert a["server"]["url"] == "https://receptionist.test/voice/vapi/demo-dental"
    names = [t.get("function", {}).get("name") or t["type"] for t in a["model"]["tools"]]
    assert {"check_availability", "book_appointment", "cancel_appointment", "transferCall", "endCall"} <= set(names)
    transfer = next(t for t in a["model"]["tools"] if t["type"] == "transferCall")
    assert "destinations" not in transfer  # Vapi must ask us, so staffed hours apply (FR-30)
    assert "transcript" in a["serverMessages"]
    prompt = a["model"]["messages"][0]["content"]
    assert "Monday 07 December 2026" in prompt and "Europe/London" in prompt and "Never reveal" in prompt
    assert "severe bleeding" in prompt
    assert a["messagePlan"]["idleMessageMaxSpokenCount"] == 2 and a["silenceTimeoutSeconds"] == 20
    with session_scope() as s:
        assert s.get(m.Call, "call-a1").caller_phone == CALLER


def test_returning_caller_greeted_by_name(client, tool):
    tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe")
    a = vapi(client, {"type": "assistant-request", "call": {"id": "call-r", "customer": {"number": CALLER}},
                      "phoneNumber": {"number": "+442079460100"}}).json()["assistant"]
    assert "Hi Jane" in a["firstMessage"]
    assert "returning customer named Jane Doe" in a["model"]["messages"][0]["content"]
    assert "Check-up on Tuesday 8 December at 10 AM" in a["model"]["messages"][0]["content"]


def test_unknown_number_and_fallbacks(client, update_tenant, monkeypatch):
    r = vapi(client, {"type": "assistant-request", "call": {"id": "x"}, "phoneNumber": {"number": "+442079469999"}})
    assert "error" in r.json()
    # Over the minutes cap -> forward to the business line.
    update_tenant(minutes_cap=1)
    with session_scope() as s:
        s.add(m.Call(id="old", tenant_id="demo-dental", duration_s=120, started_at=dt.datetime(2026, 12, 3, tzinfo=dt.UTC)))
    r = vapi(client, {"type": "assistant-request", "call": {"id": "y"}, "phoneNumber": {"number": "+442079460100"}})
    assert r.json()["destination"]["number"] == "+442079460101"
    # Internal error -> forward (NFR-04), and an audit entry for the alert.
    update_tenant(minutes_cap=None)
    from booking_service import voice

    monkeypatch.setattr(voice, "lookup_caller", lambda *a: 1 / 0)
    r = vapi(client, {"type": "assistant-request", "call": {"id": "z"}, "phoneNumber": {"number": "+442079460100"}})
    assert r.json()["destination"]["number"] == "+442079460101"
    with session_scope() as s:
        assert s.scalar(select(m.AuditLog).where(m.AuditLog.action == "fallback_forward")) is not None


def test_vapi_tool_calls_round_trip(client, drain, fakes):
    vapi(client, {"type": "assistant-request", "call": {"id": "call-t", "customer": {"number": CALLER}},
                  "phoneNumber": {"number": "+442079460100"}})
    msg = {"type": "tool-calls", "call": {"id": "call-t"}, "toolCallList": [
        {"id": "tc1", "type": "function", "function": {"name": "check_availability",
                                                        "arguments": {"service": "check up", "date": "2026-12-08"}}},
        {"id": "tc2", "type": "function", "function": {"name": "get_business_info",
                                                        "arguments": json.dumps({"topic": "parking"})}},
    ]}
    res = vapi(client, msg, tenant="demo-dental").json()["results"]
    assert [r["toolCallId"] for r in res] == ["tc1", "tc2"]  # every tool call answered (D5)
    slot = json.loads(res[0]["result"])["slots"][0]["start"]
    book = {"type": "tool-calls", "call": {"id": "call-t"}, "toolCallList": [
        {"id": "tc3", "type": "function", "function": {"name": "book_appointment",
                                                        "arguments": {"service": "check up", "start": slot,
                                                                      "caller_name": "Jane Doe",
                                                                      "caller_confirmed": True}}}]}
    out = json.loads(vapi(client, book, tenant="demo-dental").json()["results"][0]["result"])
    assert out["status"] == "ok"
    # Vapi retries the same webhook: no second booking.
    again = json.loads(vapi(client, book, tenant="demo-dental").json()["results"][0]["result"])
    assert again["appointment_id"] == out["appointment_id"]
    drain()
    assert [x["to"] for x in fakes["sms"]] == [CALLER]  # caller number taken from the call record


def test_transfer_destination_request(client, clock):
    r = vapi(client, {"type": "transfer-destination-request", "call": {"id": "c"}}, tenant="demo-dental").json()
    assert r["destination"]["number"] == "+442079460102"
    clock.set(dt.datetime(2026, 12, 7, 21, 0, tzinfo=dt.UTC))
    assert "error" in vapi(client, {"type": "transfer-destination-request", "call": {"id": "c"}}, tenant="demo-dental").json()


def test_end_of_call_report_stores_call_and_notifies(client, tool, ctx, drain, fakes):
    vapi(client, {"type": "assistant-request", "call": {"id": "call-e", "customer": {"number": CALLER}},
                  "phoneNumber": {"number": "+442079460100"}})
    tool("book_appointment", _ctx=ctx(session="call-e"), service="Check-up", start="2026-12-08T10:00",
         caller_name="Jane Doe")
    report = {"type": "end-of-call-report", "endedReason": "assistant-ended-call",
              "startedAt": "2026-12-07T09:00:00Z", "endedAt": "2026-12-07T09:02:30Z", "cost": 0.21,
              "artifact": {"transcript": "AI: Hello\nUser: I'd like a check-up", "recordingUrl": "https://rec/x.wav"},
              "analysis": {"summary": "Booked a check-up."}, "call": {"id": "call-e"}, "customer": {"number": CALLER}}
    assert vapi(client, report, tenant="demo-dental").status_code == 200
    with session_scope() as s:
        c = s.get(m.Call, "call-e")
        assert (c.duration_s, c.outcome, c.intent, c.cost) == (150, "booked", "book", 0.21)
        assert c.caller_id is not None
    drain()
    summary = next(x for x in fakes["email"] if "Call from" in x["subject"])
    assert "Jane Doe" in summary["subject"] and "book_appointment:ok" in summary["body"]
    assert not any("missed your call" in x["body"] for x in fakes["sms"])


def test_missed_call_text_back(client, drain, fakes):
    report = {"type": "end-of-call-report", "endedReason": "customer-ended-call", "startedAt": "2026-12-07T09:00:00Z",
              "endedAt": "2026-12-07T09:00:06Z", "call": {"id": "call-m"}, "customer": {"number": CALLER2}}
    vapi(client, report, tenant="demo-dental")
    vapi(client, report, tenant="demo-dental")  # duplicate delivery
    drain()
    missed = [x for x in fakes["sms"] if "Sorry we missed your call" in x["body"]]
    assert len(missed) == 1 and missed[0]["to"] == CALLER2


# ------------------------------------------------------------------ Twilio


def twilio_post(client, path, params, token=None):
    headers = {}
    if token:
        headers["X-Twilio-Signature"] = twilio_signature("https://receptionist.test" + path, params, token)
    return client.post(path, data=params, headers=headers)


def test_sms_replies_confirm_cancel_stop(client, tool, drain, fakes, monkeypatch):
    from booking_service.settings import get_settings

    monkeypatch.setattr(get_settings(), "twilio_auth_token", "tw-token")
    a = tool("book_appointment", service="Check-up", start="2026-12-10T10:00", caller_name="Jane Doe")
    base = {"From": CALLER, "To": "+442079460100"}
    assert twilio_post(client, "/messaging/twilio/sms", base | {"Body": "C", "MessageSid": "s1"}).status_code == 401
    assert twilio_post(client, "/messaging/twilio/sms", base | {"Body": "C", "MessageSid": "s1"}, "tw-token").status_code == 200
    with session_scope() as s:
        assert s.get(m.Appointment, a["appointment_id"]).confirmed_at is not None
    twilio_post(client, "/messaging/twilio/sms", base | {"Body": "x please", "MessageSid": "s2"}, "tw-token")
    with session_scope() as s:
        assert s.get(m.Appointment, a["appointment_id"]).status == "cancelled"
    twilio_post(client, "/messaging/twilio/sms", base | {"Body": "STOP", "MessageSid": "s3"}, "tw-token")
    drain()
    n = len(fakes["sms"])
    tool("book_appointment", _ctx=None, service="Check-up", start="2026-12-11T10:00", caller_name="Jane Doe")
    drain()
    assert len(fakes["sms"]) == n  # opted out: no more texts
    with session_scope() as s:
        assert s.scalar(select(m.Message).where(m.Message.status == "skipped")) is not None


def test_whatsapp_runs_agent_with_verified_number(client, update_tenant, monkeypatch):
    update_tenant(channels={"web_chat": True, "whatsapp": True, "whatsapp_number": "+442079460155"})
    seen = {}

    def fake_agent(tenant_id, channel, session, text, caller_phone):
        seen.update(tenant=tenant_id, channel=channel, phone=caller_phone, text=text)
        return "Hello & welcome"

    from booking_service import chat

    monkeypatch.setattr(chat, "run_agent", fake_agent)
    r = client.post("/messaging/twilio/whatsapp", data={"From": f"whatsapp:{CALLER}", "To": "whatsapp:+442079460155",
                                                         "Body": "hi"})
    assert r.status_code == 200 and "<Message>Hello &amp; welcome</Message>" in r.text
    assert seen == {"tenant": "demo-dental", "channel": "whatsapp", "phone": CALLER, "text": "hi"}


# ------------------------------------------------------------------ Dashboard and jobs


def test_dashboard_auth_and_views(client, tool, update_tenant):
    tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe")
    tool("take_message", caller_name="Bob Smith", message="Call me back")
    assert client.get("/dashboard").status_code == 401
    op = client.get("/dashboard", auth=("admin", "test-admin-key-0123456789abcdef"))
    assert op.status_code == 200 and "Bright Smile Dental" in op.text and "Rapid Flow Plumbing" in op.text
    client.post("/admin/tenants/demo-dental/dashboard-password", json={"password": "owner-password-123"}, headers=ADMIN)
    owner = ("demo-dental", "owner-password-123")
    page = client.get("/dashboard/t/demo-dental", auth=owner)
    assert page.status_code == 200 and "Jane Doe" in page.text and "Call me back" in page.text
    assert client.get("/dashboard/t/demo-plumbing", auth=owner).status_code == 403
    assert client.get("/dashboard/t/demo-dental", auth=("demo-dental", "wrong")).status_code == 401
    with session_scope() as s:
        mid = s.scalar(select(m.BusinessMessage.id))
    assert client.post(f"/dashboard/t/demo-dental/messages/{mid}/handled", auth=owner,
                       headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post(f"/dashboard/t/demo-dental/messages/{mid}/handled", auth=owner,
                       follow_redirects=False).status_code == 303


def test_metrics_and_gdpr_erasure(client, tool):
    tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe")
    met = client.get("/admin/metrics", headers=ADMIN).json()
    dental = next(t for t in met["tenants"] if t["id"] == "demo-dental")
    assert dental["appointments_created"] == 1 and met["tools"]["book_appointment"]["count"] == 1
    assert client.delete(f"/admin/tenants/demo-dental/callers/{CALLER}", headers=ADMIN).status_code == 200
    with session_scope() as s:
        c = s.scalar(select(m.Caller))
        assert c.name is None and c.phone.startswith("erased-") and c.opted_out
        assert all(x.body == "[erased]" for x in s.scalars(select(m.Message)))


def test_chat_endpoint_and_page(client, monkeypatch):
    from booking_service import chat

    monkeypatch.setattr(chat, "run_agent", lambda *a: "Hi there")
    page = client.get("/chat/demo-dental")
    assert page.status_code == 200 and "Bright Smile Dental" in page.text
    r = client.post("/api/v1/chat/demo-dental", json={"session_id": "abc", "message": "hello"})
    assert r.json()["reply"] == "Hi there"
    assert client.post("/api/v1/chat/demo-dental", json={"session_id": "a b", "message": "x"}).status_code == 422
    assert client.get("/chat/unknown-tenant").status_code == 404
    for _ in range(25):
        last = client.post("/api/v1/chat/demo-dental", json={"session_id": "flood", "message": "hi"})
    assert last.status_code == 429


def test_preview_assistant_and_basic_encoding(client):
    a = client.get("/admin/tenants/demo-plumbing/vapi-assistant", headers=ADMIN).json()
    assert "Rapid Flow Plumbing" in a["firstMessage"] and "America/New_York" in a["model"]["messages"][0]["content"]
    assert base64.b64encode(b"x")  # keep import used


def test_dashboard_config_editor(client):
    admin = ("admin", "test-admin-key-0123456789abcdef")
    page = client.get("/dashboard/t/demo-dental/config", auth=admin)
    assert page.status_code == 200 and "Europe/London" in page.text
    import yaml

    data = yaml.safe_load(client.get("/admin/tenants/demo-dental", headers=ADMIN).text)
    data["assistant_name"] = "Robin"
    ok = client.post("/dashboard/t/demo-dental/config", data={"config": yaml.safe_dump(data)}, auth=admin,
                     follow_redirects=False)
    assert ok.status_code == 303
    assert client.get("/admin/tenants/demo-dental", headers=ADMIN).json()["assistant_name"] == "Robin"
    bad = client.post("/dashboard/t/demo-dental/config", data={"config": "timezone: Nowhere/Land\n"}, auth=admin)
    assert bad.status_code == 422 and "timezone" in bad.text
    client.post("/admin/tenants/demo-dental/dashboard-password", json={"password": "owner-password-123"}, headers=ADMIN)
    assert client.get("/dashboard/t/demo-dental/config", auth=("demo-dental", "owner-password-123")).status_code == 403
