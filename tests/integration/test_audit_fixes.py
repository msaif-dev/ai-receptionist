"""Tests for the gaps found in the independent audit (December 2026)."""

import datetime as dt
import json

import pytest
from sqlalchemy import select, text, update

from booking_service import models as m
from booking_service import tenant_config as tc
from booking_service.db import session_scope
from booking_service.service import ToolContext, call_tool
from tests.conftest import CALLER, CALLER2, CALLER3
from tests.integration.test_http import ADMIN, vapi


def _code(fakes) -> str:
    body = [x["body"] for x in fakes["sms"] if "verification code" in x["body"]][-1]
    return "".join(ch for ch in body.split("code is")[1] if ch.isdigit())[:6]


# --------------------------------------------------------------------------- FR-34 cache across workers


def test_config_change_reaches_every_worker(tool):
    with session_scope() as s:
        assert tc.get_config(s, "demo-dental").status == "active"  # cached in this "worker"
    # Another worker pauses the tenant: it writes the row and bumps the version, never touching our cache.
    with session_scope() as s:
        s.execute(update(m.Tenant).where(m.Tenant.id == "demo-dental")
                  .values(status="paused", config_version=m.Tenant.config_version + 1))
    assert tool("check_availability", service="Check-up")["status"] == "tenant_paused"


# --------------------------------------------------------------------------- FR-13 explicit yes in code


def test_booking_needs_explicit_confirmation(tool):
    r = tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe",
             caller_confirmed=False)
    assert r["status"] == "confirmation_required"
    with session_scope() as s:
        assert s.scalar(select(m.Appointment)) is None
    a = tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe")
    assert tool("cancel_appointment", appointment_id=a["appointment_id"], caller_confirmed=False)["status"] == \
        "confirmation_required"
    api = ToolContext(tenant_id="demo-dental", channel="api")
    assert call_tool(api, "book_appointment", {"service": "Check-up", "start": "2026-12-09T10:00",
                                               "caller_name": "B", "caller_phone": CALLER2})["status"] == "ok"


# --------------------------------------------------------------------------- ownership on cancel / reschedule


def test_cancel_and_reschedule_check_ownership(tool, ctx):
    a = tool("book_appointment", service="Check-up", start="2026-12-10T10:00", caller_name="Jane Doe")
    stranger = ctx(session="evil", phone=CALLER3)
    assert tool("cancel_appointment", _ctx=stranger, appointment_id=a["ref"])["status"] == "verification_required"
    assert tool("reschedule_appointment", _ctx=stranger, appointment_id=a["appointment_id"],
                new_start="2026-12-11T10:00")["status"] == "verification_required"
    assert tool("cancel_appointment", _ctx=stranger, appointment_id=a["ref"], caller_name="Jane")["status"] == "ok"


# --------------------------------------------------------------------------- NFR-12 web chat phone proof


def test_web_chat_must_verify_phone_before_booking(tool, ctx, drain, fakes):
    web = ctx(channel="chat", session="web-1", phone=None)
    args = {"service": "Check-up", "start": "2026-12-08T10:00", "caller_name": "Jane Doe", "caller_phone": CALLER}
    assert tool("book_appointment", _ctx=web, **args)["status"] == "phone_verification_required"
    assert tool("send_verification_code", _ctx=web, caller_phone=CALLER)["status"] == "ok"
    drain()
    code = _code(fakes)
    wrong = "000000" if code != "000000" else "111111"
    assert tool("check_verification_code", _ctx=web, caller_phone=CALLER, code=wrong)["status"] == "wrong_code"
    assert tool("check_verification_code", _ctx=web, caller_phone=CALLER, code=code)["status"] == "ok"
    assert tool("book_appointment", _ctx=web, **args)["status"] == "ok"
    drain()
    assert any("is booked" in x["body"] and x["to"] == CALLER for x in fakes["sms"])
    # A different session has not proven anything.
    other = ctx(channel="chat", session="web-2", phone=None)
    assert tool("book_appointment", _ctx=other, **(args | {"start": "2026-12-09T10:00"}))["status"] == \
        "phone_verification_required"


def test_verification_codes_are_rate_limited(tool, ctx):
    web = ctx(channel="chat", session="web-x", phone=None)
    for _ in range(3):
        assert tool("send_verification_code", _ctx=web, caller_phone=CALLER2)["status"] == "ok"
    assert tool("send_verification_code", _ctx=web, caller_phone=CALLER2)["status"] == "rate_limited"


def test_chat_without_verification_sends_no_sms(tool, ctx, drain, fakes, update_tenant):
    update_tenant(chat_phone_verification=False)
    web = ctx(channel="chat", session="web-3", phone=None)
    r = tool("book_appointment", _ctx=web, service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe",
             caller_phone=CALLER2, email="jane@example.com")
    assert r["status"] == "ok" and r["ref"] in r["message"]
    drain()
    assert fakes["sms"] == [] and fakes["email"][0]["to"] == "jane@example.com"


# --------------------------------------------------------------------------- section 5.5 silent retry


def test_one_silent_retry(tool, monkeypatch):
    from booking_service import service

    real, calls = service._providers, {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database blip")
        return real(*a, **k)

    monkeypatch.setattr(service, "_providers", flaky)
    assert tool("check_availability", service="Check-up", date="2026-12-08")["status"] == "ok"
    with session_scope() as s:
        inv = s.scalars(select(m.ToolInvocation).where(m.ToolInvocation.tool == "check_availability")).all()
    assert len(inv) == 1 and inv[0].status == "ok"


# --------------------------------------------------------------------------- FR-25 emails on change


def test_emails_on_reschedule_and_cancel(tool, drain, fakes):
    a = tool("book_appointment", service="Check-up", start="2026-12-10T10:00", caller_name="Jane Doe",
             email="jane@example.com")
    b = tool("reschedule_appointment", appointment_id=a["appointment_id"], new_start="2026-12-11T10:00")
    tool("cancel_appointment", appointment_id=b["appointment_id"])
    drain()
    subjects = [x["subject"] for x in fakes["email"] if x["to"] == "jane@example.com"]
    assert any("has moved to" in s for s in subjects) and any("is cancelled" in s for s in subjects)


# --------------------------------------------------------------------------- FR-29/30/31, NFR-04 transfers


def test_transfer_topics_route_to_a_person(tool, update_tenant):
    update_tenant(transfer_topics=["insurance"])
    assert tool("get_business_info", topic="do you accept my insurance")["status"] == "transfer_required"


def test_emergency_and_system_transfers(tool, clock, update_tenant, client):
    clock.set(dt.datetime(2026, 12, 7, 21, 0, tzinfo=dt.UTC))  # after hours
    vapi(client, {"type": "assistant-request", "call": {"id": "c-em", "customer": {"number": CALLER}},
                  "phoneNumber": {"number": "+442079460100"}})
    em = ctx_voice("c-em")
    r = call_tool(em, "transfer_to_human", {"reason": "emergency"})
    assert r["action"] == "emergency_services" and "999" in r["message"]
    update_tenant(emergency_transfer_number="+442079460199")
    assert call_tool(em, "transfer_to_human", {"reason": "emergency"})["action"] == "transfer"
    dest = vapi(client, {"type": "transfer-destination-request", "call": {"id": "c-em"}}, tenant="demo-dental").json()
    assert dest["destination"]["number"] == "+442079460199"
    # Booking system down after hours: callers go to the main line (NFR-04 mid-call).
    vapi(client, {"type": "assistant-request", "call": {"id": "c-sys", "customer": {"number": CALLER2}},
                  "phoneNumber": {"number": "+442079460100"}})
    assert call_tool(ctx_voice("c-sys", CALLER2), "transfer_to_human", {"reason": "system_error"})["action"] == "transfer"
    dest = vapi(client, {"type": "transfer-destination-request", "call": {"id": "c-sys"}}, tenant="demo-dental").json()
    assert dest["destination"]["number"] == "+442079460101"
    # A plain request after hours is refused, so the assistant offers a message (FR-30).
    plain = vapi(client, {"type": "transfer-destination-request", "call": {"id": "other"}}, tenant="demo-dental").json()
    assert "error" in plain


def ctx_voice(call_id: str, phone: str = CALLER) -> ToolContext:
    return ToolContext(tenant_id="demo-dental", channel="voice", session_id=call_id, caller_phone=phone)


def test_voice_emergency_detected_from_transcript(client, fakes):
    vapi(client, {"type": "assistant-request", "call": {"id": "c-t", "customer": {"number": CALLER}},
                  "phoneNumber": {"number": "+442079460100"}})
    msg = {"type": "transcript", "role": "user", "transcriptType": "final",
           "transcript": "my face is swelling and I feel faint",
           "call": {"id": "c-t", "monitor": {"controlUrl": "https://ctl.example/c-t"}}}
    vapi(client, msg, tenant="demo-dental")
    vapi(client, msg, tenant="demo-dental")  # said once only
    assert len(fakes["voice"].said) == 1 and "999" in fakes["voice"].said[0][1]
    with session_scope() as s:
        assert s.get(m.Call, "c-t").emergency_handled
    vapi(client, msg | {"transcript": "a check-up please"}, tenant="demo-dental")
    assert len(fakes["voice"].said) == 1


def test_database_down_still_forwards_from_tenant_files(client, monkeypatch):
    from sqlalchemy.exc import OperationalError

    from booking_service import voice

    def down(*a, **k):
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    monkeypatch.setattr(voice, "tenant_by_phone", down)
    monkeypatch.setattr(voice, "get_config", down)
    r = vapi(client, {"type": "assistant-request", "call": {"id": "c-db"}, "phoneNumber": {"number": "+442079460100"}})
    assert r.json()["destination"]["number"] == "+442079460101"


# --------------------------------------------------------------------------- FR-27 dropped and silent calls


@pytest.mark.parametrize("reason, tools, expected", [
    ("customer-ended-call", ["check_availability"], "sorry, it looks like we got cut off"),
    ("silence-timed-out", [], "sorry, it looks like we got cut off"),
    ("assistant-ended-call", [], None),
])
def test_dropped_and_silent_calls_get_text_back(client, tool, ctx, drain, fakes, reason, tools, expected):
    call_id = f"c-{reason}"
    vapi(client, {"type": "assistant-request", "call": {"id": call_id, "customer": {"number": CALLER2}},
                  "phoneNumber": {"number": "+442079460100"}})
    for t in tools:
        tool(t, _ctx=ctx(session=call_id, phone=CALLER2), service="Check-up", date="2026-12-08")
    vapi(client, {"type": "end-of-call-report", "endedReason": reason, "startedAt": "2026-12-07T09:00:00Z",
                  "endedAt": "2026-12-07T09:01:30Z", "call": {"id": call_id}, "customer": {"number": CALLER2}},
         tenant="demo-dental")
    drain()
    texts = [x["body"] for x in fakes["sms"] if x["to"] == CALLER2]
    if expected:
        assert any(expected in b.lower() for b in texts)
    else:
        assert texts == []


# --------------------------------------------------------------------------- NFR-15 chat outcomes and latency


def test_chat_conversation_is_recorded_with_outcome(monkeypatch):
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver

    import appointment_agent.graph as g
    from appointment_agent.graph import build_graph
    from booking_service import chat

    steps = [AIMessage(content="", tool_calls=[{"name": "get_business_info", "args": {"topic": "parking"},
                                                "id": "t1"}]),
             AIMessage(content="There's a car park nearby.")]

    class M:
        def invoke(self, *a, **k):
            return steps.pop(0)

    monkeypatch.setattr(g, "load_model", lambda *a, **k: M())
    chat.reset_graph(build_graph(InMemorySaver()))
    try:
        assert chat.run_agent("demo-dental", "chat", "abc", "Is there parking?") == "There's a car park nearby."
    finally:
        chat.reset_graph(None)
    with session_scope() as s:
        c = s.get(m.Call, "demo-dental:chat:abc")
        assert c.outcome == "answered" and c.intent == "question" and "Is there parking?" in c.transcript
        tools = {t.tool for t in s.scalars(select(m.ToolInvocation).where(m.ToolInvocation.call_id == c.id))}
    assert {"get_business_info", "model_turn"} <= tools


def test_voice_metrics_completion_rate_and_latency(client, tool, ctx):
    vapi(client, {"type": "assistant-request", "call": {"id": "c-perf", "customer": {"number": CALLER}},
                  "phoneNumber": {"number": "+442079460100"}})
    tool("book_appointment", _ctx=ctx(session="c-perf"), service="Check-up", start="2026-12-08T10:00",
         caller_name="Jane Doe")
    vapi(client, {"type": "end-of-call-report", "endedReason": "assistant-ended-call",
                  "startedAt": "2026-12-07T09:00:00Z", "endedAt": "2026-12-07T09:02:00Z", "cost": 0.2,
                  "artifact": {"performanceMetrics": {"turnLatencies": [{"turnLatency": 800}, {"turnLatency": 1200}]}},
                  "call": {"id": "c-perf"}}, tenant="demo-dental")
    met = client.get("/admin/metrics", headers=ADMIN).json()
    d = next(t for t in met["tenants"] if t["id"] == "demo-dental")
    assert d["booking_completion_rate"] == 1.0 and d["voice_turn_latency_ms"] == 1000


# --------------------------------------------------------------------------- NFR-08 duplicate SMS


def test_ambiguous_sms_failure_is_not_resent(tool, drain, monkeypatch, fakes):
    from booking_service.adapters import messaging
    from booking_service.adapters.http import AmbiguousError

    class Flaky:
        def __init__(self):
            self.calls = 0

        def send(self, *a, **k):
            self.calls += 1
            raise AmbiguousError("read timeout after sending")

    flaky = Flaky()
    messaging.register("sms", flaky)
    tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe")
    drain()
    drain()
    assert flaky.calls == 1
    with session_scope() as s:
        msg = s.scalar(select(m.Message).where(m.Message.template == "sms_booked"))
        assert msg.status == "unknown"
        assert s.scalar(select(m.Alert).where(m.Alert.kind == "message_unknown")) is not None


# --------------------------------------------------------------------------- NFR-13 retention, NFR-14 erasure


def test_retention_purges_people_and_platform_recordings(tool, clock, fakes):
    from booking_service import scheduler

    tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe", notes="toothache")
    with session_scope() as s:
        s.add(m.Call(id="rec-1", tenant_id="demo-dental", channel="voice", recording_url="https://rec/1",
                     started_at=dt.datetime(2026, 12, 7, 9, 0, tzinfo=dt.UTC)))
    clock.set(dt.datetime(2027, 4, 1, tzinfo=dt.UTC))  # > 90 days later
    scheduler.complete_past()
    scheduler.purge_expired()
    with session_scope() as s:
        c = s.scalar(select(m.Caller))
        a = s.scalar(select(m.Appointment))
        assert c.name is None and c.phone.startswith("purged-") and a.notes is None
    assert "rec-1" in fakes["voice"].deleted


def test_erasure_clears_notes_and_platform_data(client, tool):
    vapi(client, {"type": "assistant-request", "call": {"id": "c-gdpr", "customer": {"number": CALLER}},
                  "phoneNumber": {"number": "+442079460100"}})
    tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe", notes="private")
    r = client.delete(f"/admin/tenants/demo-dental/callers/{CALLER}", headers=ADMIN).json()
    assert r["voice_platform_calls_deleted"] == 1
    with session_scope() as s:
        assert s.scalar(select(m.Appointment)).notes is None


# --------------------------------------------------------------------------- calendar sync backoff and alert


def test_calendar_sync_alerts_after_repeated_failures(tool, update_tenant, drain, fakes, clock):
    update_tenant(calendar={"provider": "google", "calendar_id": "clinic@example.com"})
    fakes["calendar"].fail = True
    tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe")
    for _ in range(6):
        drain()
        clock.advance(hours=7)
    with session_scope() as s:
        assert s.scalar(select(m.Alert).where(m.Alert.kind == "calendar_sync_failed")) is not None


def test_sms_call_keyword_requests_callback(client, tool, drain, fakes):
    tool("book_appointment", service="Check-up", start="2026-12-10T10:00", caller_name="Jane Doe")
    client.post("/messaging/twilio/sms", data={"From": CALLER, "To": "+442079460100", "Body": "CALL", "MessageSid": "k1"})
    drain()
    with session_scope() as s:
        assert "Callback requested" in s.scalar(select(m.BusinessMessage)).body
    assert any("will call you back" in x["body"] for x in fakes["sms"])


def test_cost_per_minute_alert(update_tenant):
    from booking_service import alerts

    with session_scope() as s:
        s.add(m.Call(id="pricey", tenant_id="demo-dental", channel="voice", duration_s=20 * 60, cost=4.0,
                     started_at=dt.datetime(2026, 12, 7, 8, 0, tzinfo=dt.UTC)))
    assert "cost_per_minute" in alerts.check_all()


def test_shared_tenant_calendar_does_not_block_other_providers(tool, update_tenant, drain, fakes, ctx):
    update_tenant(calendar={"provider": "google", "calendar_id": "shared@example.com"})
    tool("book_appointment", service="Filling", start="2026-12-08T10:00", caller_name="Jane Doe")
    drain()  # our event now sits in the shared calendar
    r = tool("book_appointment", _ctx=ctx(session="c2", phone=CALLER2), service="Filling", start="2026-12-08T10:00",
             caller_name="Bob Smith")
    assert r["status"] == "ok" and r["provider"] == "Dr Okafor"


def test_db_text_check_runs():
    with session_scope() as s:
        assert s.execute(text("SELECT 1")).scalar() == 1
    assert json.dumps({"ok": True})
