"""Double-booking prevention under concurrency (NFR-05, Phase 1 'done when')."""

import datetime as dt
import threading

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from booking_service import models as m
from booking_service.db import get_engine, session_scope
from booking_service.service import ToolContext, call_tool

N = 12


def _race(update_tenant, n: int = N) -> list[dict]:
    update_tenant(providers=[{"id": "solo", "name": "Dr Solo"}])
    barrier = threading.Barrier(n)
    results: list[dict] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        ctx = ToolContext(tenant_id="demo-dental", channel="voice", session_id=f"race-{i}",
                          caller_phone=f"+4479111234{i:02d}")
        barrier.wait()
        r = call_tool(ctx, "book_appointment", {"service": "Check-up", "start": "2026-12-08T10:00",
                                                "caller_name": f"Caller {i}",
                                                "caller_confirmed": True})
        with lock:
            results.append(r)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    return results


def _assert_one_booking(results: list[dict]) -> None:
    statuses = sorted(r["status"] for r in results)
    assert statuses.count("ok") == 1, statuses
    assert statuses.count("slot_taken") == len(results) - 1, statuses
    with session_scope() as s:
        assert s.scalar(select(func.count(m.Appointment.id)).where(m.Appointment.status == "booked")) == 1


def test_simultaneous_requests_one_booking(update_tenant):
    _assert_one_booking(_race(update_tenant))


@pytest.mark.postgres
def test_simultaneous_requests_one_booking_postgres(update_tenant):
    _assert_one_booking(_race(update_tenant, 20))


@pytest.mark.postgres
def test_exclusion_constraint_blocks_overlap_even_without_service(tool):
    """The database itself refuses overlapping bookings, whatever the application does."""
    assert get_engine().dialect.name == "postgresql"
    r = tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe")
    with session_scope() as s:
        a = s.get(m.Appointment, r["appointment_id"])
        dup = m.Appointment(tenant_id=a.tenant_id, caller_id=a.caller_id, service_id=a.service_id,
                            provider_id=a.provider_id, start_utc=a.start_utc + dt.timedelta(minutes=20),
                            end_utc=a.end_utc + dt.timedelta(minutes=20),
                            block_end_utc=a.block_end_utc + dt.timedelta(minutes=20), status="booked")
        s.add(dup)
        with pytest.raises(IntegrityError) as exc:
            s.flush()
        assert "appointments_no_overlap" in str(exc.value)
        s.rollback()
    with session_scope() as s:
        names = s.execute(text("SELECT conname FROM pg_constraint WHERE conname = 'appointments_no_overlap'")).all()
        assert names
