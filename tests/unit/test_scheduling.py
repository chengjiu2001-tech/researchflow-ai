from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from researchflow.services.scheduling import (
    due_occurrence,
    latest_occurrence,
    next_occurrence,
    parse_schedule,
    scheduled_idempotency_key,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")


def local(year, month, day, hour, minute):
    return datetime(year, month, day, hour, minute, tzinfo=SHANGHAI)


def test_daily_occurrence_uses_previous_day_before_scheduled_time():
    spec = parse_schedule({"frequency": "daily", "time": "09:00"})
    assert latest_occurrence(spec, local(2026, 10, 28, 8, 59)) == local(
        2026, 10, 27, 9, 0
    )
    assert latest_occurrence(spec, local(2026, 10, 28, 9, 0)) == local(
        2026, 10, 28, 9, 0
    )
    assert next_occurrence(spec, local(2026, 10, 28, 9, 5)) == local(
        2026, 10, 29, 9, 0
    )


def test_weekly_occurrence_handles_same_day_and_next_week():
    spec = parse_schedule({"frequency": "weekly", "day": "WED", "time": "08:30"})
    assert latest_occurrence(spec, local(2026, 10, 28, 8, 31)) == local(
        2026, 10, 28, 8, 30
    )
    assert latest_occurrence(spec, local(2026, 10, 28, 8, 29)) == local(
        2026, 10, 21, 8, 30
    )
    assert next_occurrence(spec, local(2026, 10, 28, 8, 31)) == local(
        2026, 11, 4, 8, 30
    )


def test_monthly_occurrence_clamps_to_last_day_of_short_month():
    spec = parse_schedule({"frequency": "monthly", "day": "31", "time": "20:00"})
    assert latest_occurrence(spec, local(2026, 3, 1, 0, 0)) == local(
        2026, 2, 28, 20, 0
    )
    assert latest_occurrence(spec, local(2026, 2, 28, 20, 1)) == local(
        2026, 2, 28, 20, 0
    )
    assert next_occurrence(spec, local(2026, 2, 28, 20, 1)) == local(
        2026, 3, 31, 20, 0
    )


def test_disabled_catch_up_skips_occurrences_outside_grace():
    spec = parse_schedule({"frequency": "daily", "time": "09:00"})
    assert due_occurrence(
        spec, local(2026, 10, 28, 9, 14), grace_seconds=900
    ) == local(2026, 10, 28, 9, 0)
    assert (
        due_occurrence(spec, local(2026, 10, 28, 9, 16), grace_seconds=900)
        is None
    )


def test_catch_up_returns_latest_missed_occurrence():
    spec = parse_schedule(
        {"frequency": "daily", "time": "09:00", "catch_up": True}
    )
    assert due_occurrence(
        spec, local(2026, 10, 28, 13, 0), grace_seconds=900
    ) == local(2026, 10, 28, 9, 0)


def test_schedule_rejects_invalid_values():
    with pytest.raises(ValueError):
        parse_schedule({"frequency": "hourly"})
    with pytest.raises(ValueError):
        parse_schedule({"frequency": "weekly", "day": "FUNDAY"})
    with pytest.raises(ValueError):
        parse_schedule({"frequency": "daily", "time": "9:00"})
    with pytest.raises(ValueError):
        parse_schedule({"frequency": "daily", "timezone": "Mars/Olympus"})


def test_idempotency_key_is_stable_for_the_same_occurrence():
    import uuid

    watch_id = uuid.UUID("11111111-1111-1111-1111-111111111111")
    occurrence = datetime(2026, 10, 28, 1, 0, tzinfo=UTC)
    key = scheduled_idempotency_key(watch_id, occurrence)
    assert key == scheduled_idempotency_key(watch_id, occurrence)
    assert str(watch_id) in key
    assert key.endswith(":DELTA")
