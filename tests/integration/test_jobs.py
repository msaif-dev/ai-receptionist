"""Scheduled jobs: reminders, completion, retention purge, alerts."""

import datetime as dt

from sqlalchemy import select

from booking_service import alerts, scheduler
from booking_service import models as m
from booking_service.db import session_scope


def test_reminders_24h_and_2h_sent_once(tool, clock, drain, fakes):
    tool("book_appointment", service="Check-up", start="2026-12-10T10:00", caller_name="Jane Doe")
    drain()
    fakes["sms"].clear()
    clock.set(dt.datetime(2026, 12, 9, 9, 0, tzinfo=dt.UTC))  # 25h before
    assert scheduler.send_reminders() == 0
    clock.set(dt.datetime(2026, 12, 9, 11, 0, tzinfo=dt.UTC))  # 23h before
    assert scheduler.send_reminders() == 1
    assert scheduler.send_reminders() == 0  # deduplicated
    clock.set(dt.datetime(2026, 12, 10, 8, 30, tzinfo=dt.UTC))  # 1.5h before
    assert scheduler.send_reminders() == 1
    drain()
    assert len(fakes["sms"]) == 2 and all("reminder" in x["body"] for x in fakes["sms"])


def test_no_24h_reminder_for_late_booking(tool, clock):
    clock.set(dt.datetime(2026, 12, 9, 9, 0, tzinfo=dt.UTC))
    tool("book_appointment", service="Check-up", start="2026-12-09T15:00", caller_name="Jane Doe")
    clock.set(dt.datetime(2026, 12, 9, 10, 0, tzinfo=dt.UTC))
    assert scheduler.send_reminders() == 0
    clock.set(dt.datetime(2026, 12, 9, 13, 30, tzinfo=dt.UTC))
    assert scheduler.send_reminders() == 1


def test_complete_and_purge(tool, clock):
    tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe")
    with session_scope() as s:
        s.add(m.Call(id="c-old", tenant_id="demo-dental", transcript="secret", recording_url="u",
                     started_at=dt.datetime(2026, 12, 7, 9, 0, tzinfo=dt.UTC)))
    clock.set(dt.datetime(2026, 12, 9, 0, 0, tzinfo=dt.UTC))
    assert scheduler.complete_past() == 1
    clock.set(dt.datetime(2027, 3, 20, tzinfo=dt.UTC))  # > 90 days later
    assert scheduler.purge_expired() > 0
    with session_scope() as s:
        c = s.get(m.Call, "c-old")
        assert c.transcript is None and c.recording_url is None
        assert all(x.body == "[purged]" for x in s.scalars(select(m.Message)))


def test_alerts_error_rate_minutes_and_dedupe(tool, monkeypatch, update_tenant, fakes):
    from booking_service import service

    monkeypatch.setattr(service, "_providers", lambda *a, **k: 1 / 0)
    for _ in range(6):
        tool("check_availability", service="Check-up", date="2026-12-08")
    update_tenant(minutes_cap=10)
    with session_scope() as s:
        s.add(m.Call(id="long", tenant_id="demo-dental", duration_s=9 * 60,
                     started_at=dt.datetime(2026, 12, 7, 8, 0, tzinfo=dt.UTC)))
    raised = alerts.check_all()
    assert "error_rate" in raised and "minutes_80" in raised
    assert alerts.check_all() == []  # once per window / month
    assert any("[AI receptionist alert] error_rate" == x["subject"] for x in fakes["email"])


def test_run_once_reports_each_job():
    out = scheduler.run_once()
    assert set(out) == {"reminders", "completed", "purged", "outbound_calls", "outbox", "alerts"}
    assert all(v >= 0 for v in out.values())
