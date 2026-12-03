import datetime as dt

from sqlalchemy import func, select

from booking_service import models as m
from booking_service.db import session_scope
from tests.conftest import CALLER, CALLER2, CALLER3


def count_booked(tenant="demo-dental") -> int:
    with session_scope() as s:
        return s.scalar(select(func.count(m.Appointment.id)).where(
            m.Appointment.tenant_id == tenant, m.Appointment.status == "booked")) or 0


def test_check_availability_returns_local_slots(tool):
    r = tool("check_availability", service="check-up", date="2026-12-08", preferred_time="10:00")
    assert r["status"] == "ok"
    assert r["slots"][0]["start"] == "2026-12-08T10:00+00:00"
    assert r["slots"][0]["spoken"] == "Tuesday 8 December at 10 AM"
    assert len(r["slots"]) <= 5


def test_book_creates_appointment_and_queues_sms_to_caller(tool, drain, fakes):
    r = tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe", notes="toothache")
    assert r["status"] == "ok" and r["spoken"] == "Tuesday 8 December at 10 AM"
    drain()
    assert len(fakes["sms"]) == 1
    sms = fakes["sms"][0]
    assert sms["to"] == CALLER and "Bright Smile Dental" in sms["body"] and r["ref"] in sms["body"]
    with session_scope() as s:
        a = s.get(m.Appointment, r["appointment_id"])
        assert a.start_utc == dt.datetime(2026, 12, 8, 10, 0, tzinfo=dt.UTC)
        assert a.block_end_utc == dt.datetime(2026, 12, 8, 10, 40, tzinfo=dt.UTC)
        assert a.caller.name == "Jane Doe" and a.source == "voice"


def test_retry_in_same_call_is_idempotent(tool, drain, fakes):
    a = tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe")
    b = tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe")
    assert b["status"] == "ok" and b["replayed"] and b["appointment_id"] == a["appointment_id"]
    drain()
    drain()
    assert count_booked() == 1 and len(fakes["sms"]) == 1


def test_second_provider_used_then_slot_taken_with_alternatives(tool, ctx):
    tool("book_appointment", service="Filling", start="2026-12-08T10:00", caller_name="A One")
    r2 = tool("book_appointment", _ctx=ctx(session="call-2", phone=CALLER2), service="Filling",
              start="2026-12-08T10:00", caller_name="B Two")
    assert r2["status"] == "ok" and r2["provider"] == "Dr Okafor"
    r3 = tool("book_appointment", _ctx=ctx(session="call-3", phone=CALLER3), service="Filling",
              start="2026-12-08T10:00", caller_name="C Three")
    assert r3["status"] == "slot_taken"
    assert len(r3["alternatives"]) == 3
    assert all(a["start"] != "2026-12-08T10:00+00:00" for a in r3["alternatives"])
    assert count_booked() == 2


def test_requested_time_taken_offers_three_nearest(tool, ctx, update_tenant):
    update_tenant(providers=[{"id": "solo", "name": "Dr Solo"}])
    tool("book_appointment", service="Check-up", start="2026-12-08T14:00", caller_name="A One")
    r = tool("check_availability", _ctx=ctx(session="c2", phone=CALLER2), service="Check-up", date="2026-12-08",
             preferred_time="14:00")
    assert r["requested_available"] is False
    assert len(r["slots"]) == 3
    assert "isn't available" in r["message"]


def test_rules_rejections(tool):
    assert tool("book_appointment", service="Check-up", start="2026-12-08T07:00", caller_name="J")["status"] == "outside_hours"
    assert tool("book_appointment", service="Check-up", start="2026-12-25T10:00", caller_name="J")["status"] == "holiday"
    assert tool("book_appointment", service="Check-up", start="2026-12-07T09:30", caller_name="J")["status"] == "too_soon"
    assert tool("book_appointment", service="Check-up", start="2026-12-01T10:00", caller_name="J")["status"] == "in_past"
    far = tool("book_appointment", service="Check-up", start="2027-03-01T10:00", caller_name="J")
    assert far["status"] == "too_far_ahead" and "60 days" in far["message"]
    assert tool("check_availability", service="Check-up", date="2027-03-01")["status"] == "too_far_ahead"
    closed = tool("check_availability", service="Check-up", date="2026-12-25")
    assert "closed on Friday 25 December" in closed["message"] and closed["slots"]


def test_argument_validation(tool):
    assert tool("book_appointment", service="Root canal", start="2026-12-08T10:00", caller_name="J")["status"] == "unknown_service"
    assert tool("book_appointment", service="Check-up", start="tuesday", caller_name="J")["status"] == "invalid_start"
    assert tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="")["status"] == "name_required"
    assert tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="J",
                caller_phone="12")["status"] == "invalid_phone"
    assert tool("check_availability", service="Check-up", date="08/12/2026")["status"] == "invalid_date"
    assert tool("no_such_tool")["status"] == "unknown_tool"
    assert tool("check_availability")["status"] == "service_required"
    # Extra arguments (e.g. a tenant_id the model invents) are ignored, never used.
    r = tool("check_availability", service="Check-up", date="2026-12-08", tenant_id="demo-plumbing")
    assert r["status"] == "ok" and r["service"] == "Check-up"


def test_find_appointments_and_verification(tool, ctx):
    tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe")
    tool("book_appointment", service="Check-up", start="2026-12-09T10:00", caller_name="Jane Doe")
    mine = tool("find_appointments")
    assert len(mine["appointments"]) == 2 and mine["caller_name"] == "Jane Doe"
    other = ctx(session="call-x", phone=CALLER2)
    assert tool("find_appointments", _ctx=other, caller_phone=CALLER)["status"] == "verification_required"
    assert tool("find_appointments", _ctx=other, caller_phone=CALLER, caller_name="Bob")["status"] == "verification_required"
    ok = tool("find_appointments", _ctx=other, caller_phone=CALLER, caller_name="jane")
    assert len(ok["appointments"]) == 2
    assert tool("find_appointments", _ctx=other)["appointments"] == []


def test_reschedule_moves_and_keeps_old_when_new_slot_taken(tool, ctx, drain, fakes, update_tenant):
    update_tenant(providers=[{"id": "solo", "name": "Dr Solo"}])
    a = tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe")
    tool("book_appointment", _ctx=ctx(session="c2", phone=CALLER2), service="Check-up", start="2026-12-09T11:00",
         caller_name="Bob")
    bad = tool("reschedule_appointment", appointment_id=a["appointment_id"], new_start="2026-12-09T11:00")
    assert bad["status"] == "slot_taken" and "unchanged" in bad["message"]
    with session_scope() as s:
        assert s.get(m.Appointment, a["appointment_id"]).status == "booked"
    # Overlapping its own old slot is fine (old is released in the same transaction).
    ok = tool("reschedule_appointment", appointment_id=a["ref"], new_start="2026-12-08T10:15")
    assert ok["status"] == "ok" and ok["previous_appointment_id"] == a["appointment_id"]
    with session_scope() as s:
        assert s.get(m.Appointment, a["appointment_id"]).status == "cancelled"
        assert s.get(m.Appointment, ok["appointment_id"]).rescheduled_from_id == a["appointment_id"]
    again = tool("reschedule_appointment", appointment_id=a["appointment_id"], new_start="2026-12-08T10:15")
    assert again["replayed"] is True
    drain()
    assert any("has moved to Tuesday 8 December at 10:15 AM" in x["body"] for x in fakes["sms"])


def test_cancel_and_cutoff(tool, clock, drain, fakes):
    a = tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe")
    b = tool("book_appointment", service="Check-up", start="2026-12-14T10:00", caller_name="Jane Doe")
    clock.set(dt.datetime(2026, 12, 7, 12, 0, tzinfo=dt.UTC))  # 22h before a
    late = tool("cancel_appointment", appointment_id=a["appointment_id"])
    assert late["status"] == "inside_cutoff"
    assert tool("reschedule_appointment", appointment_id=a["appointment_id"], new_start="2026-12-10T10:00")["status"] == "inside_cutoff"
    ok = tool("cancel_appointment", appointment_id=b["appointment_id"])
    assert ok["status"] == "ok"
    assert tool("cancel_appointment", appointment_id=b["appointment_id"])["replayed"] is True
    assert tool("cancel_appointment", appointment_id="nope")["status"] == "not_found"
    drain()
    assert sum("is cancelled" in x["body"] for x in fakes["sms"]) == 1


def test_sms_only_goes_to_verified_caller_on_voice(tool, drain, fakes):
    """NFR-12: a caller cannot make the system text a third party."""
    tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe",
         caller_phone=CALLER3)
    drain()
    assert [x["to"] for x in fakes["sms"]] == [CALLER]


def test_sms_daily_cap_per_number(tool, ctx, drain, fakes):
    api = ctx(channel="api", session=None, phone=None)
    for day in range(8, 16):
        start = f"2026-12-{day:02d}T10:00"
        tool("book_appointment", _ctx=api, service="Check-up", start=start, caller_name="Spam Target",
             caller_phone=CALLER2)
    drain()
    assert len([x for x in fakes["sms"] if x["to"] == CALLER2]) == 6  # SMS_DAILY_CAP_PER_NUMBER


def test_tenant_isolation(tool, ctx):
    tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe")
    plumber = ctx(tenant="demo-plumbing", session="p1")
    assert tool("find_appointments", _ctx=plumber)["appointments"] == []
    with session_scope() as s:
        appt_id = s.scalar(select(m.Appointment.id))
    assert tool("cancel_appointment", _ctx=plumber, appointment_id=appt_id)["status"] == "not_found"


def test_paused_tenant(tool, update_tenant):
    update_tenant(status="paused")
    assert tool("check_availability", service="Check-up")["status"] == "tenant_paused"


def test_business_info(tool, ctx):
    assert "pay-and-display" in tool("get_business_info", topic="where can I park my car")["answer"]
    assert "Monday 09:00 to 17:30" in tool("get_business_info", topic="opening hours")["answer"]
    assert "Christmas" in tool("get_business_info", topic="when are you open")["answer"]
    assert tool("get_business_info", topic="how much is a filling")["status"] == "unknown"
    assert tool("get_business_info", topic="do you sell toothbrushes")["status"] == "unknown"
    plumber = ctx(tenant="demo-plumbing")
    assert "from $149" in tool("get_business_info", _ctx=plumber, topic="how much does drain cleaning cost")["answer"]


def test_transfer_and_take_message(tool, clock, drain, fakes):
    assert tool("transfer_to_human", reason="asked")["action"] == "transfer"  # Monday 09:00
    clock.set(dt.datetime(2026, 12, 7, 20, 0, tzinfo=dt.UTC))
    closed = tool("transfer_to_human", reason="asked")
    assert closed["status"] == "closed" and closed["action"] == "take_message"
    r = tool("take_message", caller_name="Jane Doe", message="Please call me about my bill")
    assert r["status"] == "ok"
    drain()
    assert fakes["email"][0]["to"] == "frontdesk@example.com" and "Please call me" in fakes["email"][0]["body"]


def test_calendar_sync_retries_and_busy_blocks(tool, update_tenant, drain, fakes, clock):
    update_tenant(calendar={"provider": "google", "calendar_id": "clinic@example.com"})
    cal = fakes["calendar"]
    cal.fail = True
    r = tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe")
    assert r["status"] == "ok"  # calendar outage never blocks a booking (DB is the source of truth)
    drain()
    with session_scope() as s:
        assert s.get(m.Appointment, r["appointment_id"]).calendar_sync == "retry"
    cal.fail = False
    drain()  # backoff: not retried yet
    with session_scope() as s:
        assert s.get(m.Appointment, r["appointment_id"]).calendar_sync == "retry"
    clock.advance(minutes=3)
    drain()
    with session_scope() as s:
        a = s.get(m.Appointment, r["appointment_id"])
        assert a.calendar_sync == "synced" and a.calendar_event_id in cal.events
    # A block staff put straight into the calendar makes that time unavailable.
    cal.blocks.append((dt.datetime(2026, 12, 9, 9, 0, tzinfo=dt.UTC), dt.datetime(2026, 12, 9, 17, 0, tzinfo=dt.UTC)))
    from booking_service.adapters.calendar import busy_cache

    busy_cache.clear()
    assert tool("book_appointment", service="Check-up", start="2026-12-09T10:00", caller_name="J D")["status"] == "slot_taken"
    tool("cancel_appointment", appointment_id=r["appointment_id"])
    drain()
    assert r["appointment_id"] not in [e for e in cal.events]  # deleted
    with session_scope() as s:
        assert s.get(m.Appointment, r["appointment_id"]).calendar_sync == "deleted"


def test_waitlist_notified_when_slot_frees(tool, ctx, drain, fakes):
    a = tool("book_appointment", service="Check-up", start="2026-12-10T10:00", caller_name="Jane Doe")
    w = tool("join_waitlist", _ctx=ctx(session="c2", phone=CALLER2), service="Check-up", date_from="2026-12-09",
             date_to="2026-12-11", caller_name="Bob Smith")
    assert w["status"] == "ok"
    tool("cancel_appointment", appointment_id=a["appointment_id"])
    drain()
    assert any(x["to"] == CALLER2 and "slot has opened" in x["body"] for x in fakes["sms"])


def test_tool_failure_returns_spoken_fallback(tool, monkeypatch):
    from booking_service import service

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(service, "_providers", boom)
    r = tool("check_availability", service="Check-up", date="2026-12-08")
    assert r["status"] == "error" and "trouble with the booking system" in r["message"]
    with session_scope() as s:
        inv = s.scalars(select(m.ToolInvocation).order_by(m.ToolInvocation.id.desc())).first()
        assert inv.status == "error" and inv.tool == "check_availability"


def test_tool_invocations_are_masked(tool):
    tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe",
         email="jane@example.com")
    with session_scope() as s:
        inv = s.scalars(select(m.ToolInvocation).where(m.ToolInvocation.tool == "book_appointment")).first()
    assert inv.args["caller_name"] == "J***" and "jane" not in str(inv.args)
