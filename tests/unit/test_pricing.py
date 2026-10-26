from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from researchflow.llm.gateway import LLMUsage, calculate_cost_usd, is_peak


def test_weekday_midday_is_peak():
    assert is_peak(datetime(2026, 10, 26, 2, 30, tzinfo=UTC)) is True
    assert is_peak(datetime(2026, 10, 26, 8, 0, tzinfo=UTC)) is True
    assert is_peak(datetime(2026, 10, 26, 12, 0, tzinfo=UTC)) is False


def test_weekend_is_off_peak():
    assert is_peak(datetime(2026, 10, 25, 2, 30, tzinfo=UTC)) is False


def test_flash_cost_uses_cache_hit_and_miss_prices():
    usage = LLMUsage(input_tokens=1_000_000, cached_input_tokens=1_000_000, output_tokens=1_000_000)
    off_peak = calculate_cost_usd(
        "deepseek-flash", usage, datetime(2026, 10, 25, 12, 0, tzinfo=UTC)
    )
    peak = calculate_cost_usd("deepseek-flash", usage, datetime(2026, 10, 26, 2, 0, tzinfo=UTC))
    assert off_peak == Decimal("0.603000")
    assert peak == Decimal("1.206000")


def test_pro_cost_includes_miss_and_output():
    usage = LLMUsage(input_tokens=1_000_000, cached_input_tokens=0, output_tokens=1_000_000)
    cost = calculate_cost_usd("deepseek-v4-pro", usage, datetime(2026, 10, 25, 12, 0, tzinfo=UTC))
    assert cost == Decimal("2.640000")


def test_unknown_model_is_rejected():
    with pytest.raises(ValueError):
        calculate_cost_usd(
            "unknown-model",
            LLMUsage(input_tokens=1, cached_input_tokens=0, output_tokens=1),
            datetime(2026, 10, 25, 12, 0, tzinfo=UTC),
        )


@pytest.mark.parametrize(
    ("hour", "expected"),
    [
        (0, False),
        (1, True),
        (3, True),
        (4, False),
        (5, False),
        (6, True),
        (9, True),
        (10, False),
        (23, False),
    ],
)
def test_peak_window_boundaries(hour, expected):
    # 2026-10-26 is a Monday.
    assert is_peak(datetime(2026, 10, 26, hour, 0, tzinfo=UTC)) is expected


def test_peak_uses_utc_for_non_utc_datetimes():
    # 10:30 at UTC+8 is 02:30 UTC on a Monday, inside the peak window.
    at_shanghai = datetime(2026, 10, 26, 10, 30, tzinfo=timezone(timedelta(hours=8)))
    assert is_peak(at_shanghai) is True


def test_pro_peak_cost():
    usage = LLMUsage(input_tokens=1_000_000, cached_input_tokens=0, output_tokens=1_000_000)
    cost = calculate_cost_usd("deepseek-v4-pro", usage, datetime(2026, 10, 26, 2, 0, tzinfo=UTC))
    assert cost == Decimal("5.280000")
