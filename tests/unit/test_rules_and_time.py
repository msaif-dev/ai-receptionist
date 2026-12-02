import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from booking_service import rules
from booking_service.tenant_config import TenantConfig
from booking_service.timeutil import TimeParseError, local_to_utc, parse_start, speak

UTC = dt.UTC
LON = ZoneInfo("Europe/London")


def make_cfg(**over) -> TenantConfig:
    data = {
        "id": "t-unit", "name": "Unit Clinic", "timezone": "Europe/London", "greeting": "Hello",
        "hours": {"mon": [["09:00", "17:00"]], "tue": [["09:00", "12:00"], ["13:00", "17:00"]],
                  "sun": [["00:00", "04:00"]]},
        "holidays": [{"date": "2026-12-25", "note": "Christmas"}],
        "rules": {"min_notice_minutes": 60, "max_days_ahead": 30, "slot_step_minutes": 15},
        "services": [{"id": "a", "name": "Check-up", "duration_minutes": 30, "buffer_minutes": 10}],
    }
    data.update(over)
    return TenantConfig.model_validate(data)


NOW = dt.datetime(2026, 12, 7, 9, 0, tzinfo=UTC)  # Monday


def test_slot_inside_hours_allowed():
    cfg = make_cfg()
    assert rules.violation(cfg, cfg.services[0], dt.datetime(2026, 12, 8, 10, 0, tzinfo=UTC), NOW) is None


def test_slot_outside_hours_rejected():
    cfg = make_cfg()
    svc = cfg.services[0]
    assert rules.violation(cfg, svc, dt.datetime(2026, 12, 8, 8, 30, tzinfo=UTC), NOW) == rules.OUTSIDE_HOURS
    # Ends after closing (16:45 + 30 min > 17:00).
    assert rules.violation(cfg, svc, dt.datetime(2026, 12, 8, 16, 45, tzinfo=UTC), NOW) == rules.OUTSIDE_HOURS
    # Falls in the lunch gap on Tuesday.
    assert rules.violation(cfg, svc, dt.datetime(2026, 12, 8, 11, 45, tzinfo=UTC), NOW) == rules.OUTSIDE_HOURS
    # Closed day (Wednesday).
    assert rules.violation(cfg, svc, dt.datetime(2026, 12, 9, 10, 0, tzinfo=UTC), NOW) == rules.OUTSIDE_HOURS


def test_holiday_notice_horizon_past():
    cfg = make_cfg(hours={d: [["09:00", "17:00"]] for d in ["mon", "tue", "wed", "thu", "fri"]})
    svc = cfg.services[0]
    assert rules.violation(cfg, svc, dt.datetime(2026, 12, 25, 10, 0, tzinfo=UTC), NOW) == rules.HOLIDAY
    assert rules.violation(cfg, svc, NOW + dt.timedelta(minutes=30), NOW) == rules.TOO_SOON
    assert rules.violation(cfg, svc, NOW - dt.timedelta(hours=1), NOW) == rules.IN_PAST
    assert rules.violation(cfg, svc, dt.datetime(2027, 1, 12, 10, 0, tzinfo=UTC), NOW) == rules.TOO_FAR


def test_buffer_respected_between_appointments():
    cfg = make_cfg()
    svc = cfg.services[0]
    existing = rules.block_for(svc, dt.datetime(2026, 12, 8, 10, 0, tzinfo=UTC))  # 10:00-10:40 incl. buffer
    assert existing.end == dt.datetime(2026, 12, 8, 10, 40, tzinfo=UTC)
    assert not rules.is_free(rules.block_for(svc, dt.datetime(2026, 12, 8, 10, 30, tzinfo=UTC)), [existing])
    assert rules.is_free(rules.block_for(svc, dt.datetime(2026, 12, 8, 10, 45, tzinfo=UTC)), [existing])
    # A slot before must also leave its own buffer: 9:30 + 30 + 10 = 10:10 > 10:00.
    assert not rules.is_free(rules.block_for(svc, dt.datetime(2026, 12, 8, 9, 30, tzinfo=UTC)), [existing])
    assert rules.is_free(rules.block_for(svc, dt.datetime(2026, 12, 8, 9, 15, tzinfo=UTC)), [existing])


def test_find_slots_excludes_busy_and_orders_by_preference():
    cfg = make_cfg()
    svc = cfg.services[0]
    day = dt.date(2026, 12, 8)
    busy = {"default": [rules.Interval(dt.datetime(2026, 12, 8, 14, 0, tzinfo=UTC), dt.datetime(2026, 12, 8, 14, 40, tzinfo=UTC))]}
    slots = rules.find_slots(cfg, svc, [day], busy, NOW, preferred="14:00")
    starts = [s.start.astimezone(LON).strftime("%H:%M") for s in slots]
    assert "14:00" not in starts and "14:15" not in starts
    assert starts[0] in ("13:15", "14:45")
    afternoon = rules.find_slots(cfg, svc, [day], {"default": []}, NOW, preferred="afternoon")
    assert all(s.start.astimezone(LON).hour >= 12 for s in afternoon)
    assert len(afternoon) == 5


def test_find_slots_multiple_providers_uses_free_one():
    cfg = make_cfg()
    svc = cfg.services[0]
    t = dt.datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    busy = {"p1": [rules.block_for(svc, t)], "p2": []}
    slots = rules.find_slots(cfg, svc, [dt.date(2026, 12, 8)], busy, NOW, preferred="10:00", limit=1)
    assert slots[0].start == t and slots[0].provider_key == "p2"


def test_local_to_utc_dst_gap_and_overlap():
    # 29 March 2026: London clocks go forward at 01:00 -> 02:00, so 01:30 does not exist.
    assert local_to_utc(dt.date(2026, 3, 29), dt.time(1, 30), LON) is None
    assert local_to_utc(dt.date(2026, 3, 29), dt.time(2, 30), LON) == dt.datetime(2026, 3, 29, 1, 30, tzinfo=UTC)
    # 25 October 2026: 01:30 happens twice; we take the first (BST).
    assert local_to_utc(dt.date(2026, 10, 25), dt.time(1, 30), LON) == dt.datetime(2026, 10, 25, 0, 30, tzinfo=UTC)


def test_slots_skip_dst_gap_on_spring_forward_sunday():
    cfg = make_cfg(rules={"min_notice_minutes": 0, "max_days_ahead": 365, "slot_step_minutes": 30})
    now = dt.datetime(2026, 3, 27, 12, 0, tzinfo=UTC)
    starts = rules.candidate_starts(cfg, cfg.services[0], dt.date(2026, 3, 29), now)
    local = [s.astimezone(LON).strftime("%H:%M") for s in starts]
    # Opening 00:00-04:00 local is only 3 real hours that night; no slot in the missing hour.
    assert "01:00" not in local and "01:30" not in local
    assert local[0] == "00:00" and "02:00" in local
    assert all((b - a) == dt.timedelta(minutes=30) or a.astimezone(LON).hour == 0 for a, b in zip(starts, starts[1:], strict=False))


def test_summer_time_booking_stored_in_utc_and_spoken_local():
    # 15 June is BST (UTC+1): 10:00 local == 09:00 UTC.
    start = parse_start("2027-06-15T10:00", LON)
    assert start == dt.datetime(2027, 6, 15, 9, 0, tzinfo=UTC)
    assert speak(start, LON) == "Tuesday 15 June at 10 AM"
    # Winter: 10:00 local == 10:00 UTC.
    assert parse_start("2026-12-08T10:00", LON) == dt.datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    # Offsets given explicitly are respected.
    assert parse_start("2027-06-15T10:00+01:00", LON) == dt.datetime(2027, 6, 15, 9, 0, tzinfo=UTC)
    assert parse_start("2027-06-15T09:00Z", LON) == dt.datetime(2027, 6, 15, 9, 0, tzinfo=UTC)


def test_parse_start_rejects_garbage_and_gap():
    with pytest.raises(TimeParseError):
        parse_start("next tuesday", LON)
    with pytest.raises(TimeParseError):
        parse_start("2026-03-29T01:30", LON)


def test_staffed_hours_default_to_opening_hours():
    cfg = make_cfg()
    assert rules.is_staffed(cfg, dt.datetime(2026, 12, 7, 10, 0, tzinfo=UTC))
    assert not rules.is_staffed(cfg, dt.datetime(2026, 12, 7, 18, 0, tzinfo=UTC))
    assert not rules.is_staffed(cfg, dt.datetime(2026, 12, 25, 10, 0, tzinfo=UTC))


def test_describe_hours():
    text = rules.describe_hours(make_cfg())
    assert "Monday 09:00 to 17:00" in text and "Wednesday closed" in text
