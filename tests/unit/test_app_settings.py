from decimal import Decimal

import pytest

from researchflow.services.app_settings import (
    AppSettingsError,
    format_recipients,
    parse_monthly_budget,
    parse_recipients,
)


def test_parse_recipients_trims_normalizes_and_dedupes_case_insensitively():
    result = parse_recipients(
        " A@Example.com,\n b@example.com\n a@example.com \n"
    )
    assert [value.casefold() for value in result] == [
        "a@example.com",
        "b@example.com",
    ]


@pytest.mark.parametrize(
    "raw",
    ["not-an-email", "a@example.com,\nbad", "a@example.com,\n\n!!!"],
)
def test_parse_recipients_rejects_invalid(raw):
    with pytest.raises(AppSettingsError) as exc_info:
        parse_recipients(raw)
    assert exc_info.value.code == "INVALID_RECIPIENT"


def test_parse_recipients_allows_empty_string():
    assert parse_recipients(" \n ") == []


def test_parse_recipients_limits_to_twenty():
    raw = "\n".join(f"user{i}@example.com" for i in range(21))
    with pytest.raises(AppSettingsError) as exc_info:
        parse_recipients(raw)
    assert exc_info.value.code == "TOO_MANY_RECIPIENTS"


def test_format_recipients_is_one_address_per_line():
    assert format_recipients(["a@example.com", "b@example.com"]) == (
        "a@example.com\nb@example.com"
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("30", "30.00"), (" 12.345 ", "12.35"), ("0.01", "0.01")],
)
def test_parse_monthly_budget_quantizes(raw, expected):
    assert parse_monthly_budget(raw) == Decimal(expected)


@pytest.mark.parametrize("raw", ["", "0", "-1", "NaN", "Infinity", "abc", "0.001"])
def test_parse_monthly_budget_rejects_invalid(raw):
    with pytest.raises(AppSettingsError) as exc_info:
        parse_monthly_budget(raw)
    assert exc_info.value.code == "INVALID_MONTHLY_BUDGET"
