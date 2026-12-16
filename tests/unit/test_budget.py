from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from researchflow.services.budget import (
    BudgetExceeded,
    BudgetSnapshot,
    budget_alert_threshold,
    budget_period,
    ensure_within_budget,
    money_str,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")


def snapshot(**overrides):
    values = {
        "enabled": True,
        "period": "2026-10",
        "start_at": datetime(2026, 9, 30, 16, 0, tzinfo=UTC),
        "end_at": datetime(2026, 10, 31, 16, 0, tzinfo=UTC),
        "limit_usd": Decimal("10.00"),
        "spent_usd": Decimal("2.00"),
        "reserved_run_usd": Decimal("3.00"),
        "reserved_plan_usd": Decimal("1.00"),
    }
    values.update(overrides)
    return BudgetSnapshot(**values)


def test_budget_period_uses_shanghai_calendar_month():
    period, start, end = budget_period(
        datetime(2026, 1, 31, 15, 59, tzinfo=UTC)
    )
    assert period == "2026-01"
    assert start == datetime(2025, 12, 31, 16, 0, tzinfo=UTC)
    assert end == datetime(2026, 1, 31, 16, 0, tzinfo=UTC)

    period, start, end = budget_period(
        datetime(2026, 1, 31, 16, 0, tzinfo=UTC)
    )
    assert period == "2026-02"
    assert start == datetime(2026, 1, 31, 16, 0, tzinfo=UTC)
    assert end == datetime(2026, 2, 28, 16, 0, tzinfo=UTC)


def test_budget_snapshot_totals_and_two_decimal_serialization():
    item = snapshot().with_request(Decimal("2.00"))
    assert item.reserved_usd == Decimal("4.00")
    assert item.committed_usd == Decimal("6.00")
    assert item.available_usd == Decimal("4.00")
    assert item.overage_usd == Decimal("0")
    assert item.as_dict(include_request=True) == {
        "enabled": True,
        "period": "2026-10",
        "limit_usd": "10.00",
        "spent_usd": "2.00",
        "reserved_usd": "4.00",
        "committed_usd": "6.00",
        "available_usd": "4.00",
        "overage_usd": "0.00",
        "requested_usd": "2.00",
    }


def test_budget_snapshot_reports_overage():
    item = snapshot(
        limit_usd=Decimal("5.00"),
        spent_usd=Decimal("4.00"),
        reserved_run_usd=Decimal("3.00"),
        reserved_plan_usd=Decimal("0"),
    )
    assert item.available_usd == Decimal("0")
    assert item.overage_usd == Decimal("2.00")


def test_ensure_within_budget_allows_equal_limit_but_not_over():
    item = snapshot(spent_usd=Decimal("5.50"))
    ensure_within_budget(item, Decimal("0.50"))

    with pytest.raises(BudgetExceeded) as exc_info:
        ensure_within_budget(item, Decimal("0.51"))
    error = exc_info.value
    assert error.code == "MONTHLY_BUDGET_EXHAUSTED"
    assert error.details["budget"]["requested_usd"] == "0.51"
    assert error.details["budget"]["committed_usd"] == "9.50"
    assert "月度预算不足" in error.message


def test_ensure_within_budget_skips_disabled_and_zero_budget():
    over = snapshot(limit_usd=Decimal("1.00"), spent_usd=Decimal("99.00"))
    ensure_within_budget(over, Decimal("0"))
    ensure_within_budget(
        snapshot(
            enabled=False,
            limit_usd=Decimal("1.00"),
            spent_usd=Decimal("99.00"),
        ),
        Decimal("5.00"),
    )


def test_budget_alert_threshold_uses_80_and_100_percent():
    assert budget_alert_threshold(snapshot()) is None
    assert budget_alert_threshold(snapshot(spent_usd=Decimal("3.99"))) is None
    assert budget_alert_threshold(snapshot(spent_usd=Decimal("4.00"))) == 80
    assert budget_alert_threshold(snapshot(spent_usd=Decimal("6.00"))) == 100
    assert budget_alert_threshold(snapshot(enabled=False, spent_usd=Decimal("10"))) is None


def test_money_str_quantizes_half_up():
    assert money_str(Decimal("1.005")) == "1.01"
    assert money_str(Decimal("0"), 4) == "0.0000"
