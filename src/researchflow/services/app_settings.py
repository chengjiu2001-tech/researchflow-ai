import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from email_validator import EmailNotValidError, validate_email
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.models import AppSettings, utcnow

MAX_EMAIL_RECIPIENTS = 20
DEFAULT_MONTHLY_BUDGET_USD = Decimal("30.00")
_TWO_PLACES = Decimal("0.01")


class AppSettingsError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


async def get_or_create_app_settings(
    session: AsyncSession,
    *,
    for_update: bool = False,
) -> AppSettings:
    now = utcnow()
    await session.execute(
        insert(AppSettings)
        .values(
            id=1,
            monthly_budget_enabled=True,
            monthly_budget_usd=DEFAULT_MONTHLY_BUDGET_USD,
            email_recipients_json=[],
            digest_email_enabled=True,
            failure_alerts_enabled=True,
            budget_alerts_enabled=True,
            notifications_started_at=now,
            last_test_email_at=None,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=[AppSettings.id])
    )
    statement = (
        select(AppSettings)
        .where(AppSettings.id == 1)
        .execution_options(populate_existing=True)
    )
    if for_update:
        statement = statement.with_for_update()
    row = await session.scalar(statement)
    if row is None:
        raise RuntimeError("app_settings row could not be created")
    return row


def parse_recipients(raw: str) -> list[str]:
    recipients: list[str] = []
    seen: set[str] = set()
    for candidate in re.split(r"[\n,]+", raw):
        candidate = candidate.strip()
        if not candidate:
            continue
        try:
            validated = validate_email(candidate, check_deliverability=False)
        except EmailNotValidError as exc:
            raise AppSettingsError(
                "INVALID_RECIPIENT",
                f"收件人邮箱格式无效：{candidate}",
            ) from exc
        normalized = validated.normalized
        key = normalized.casefold()
        if key in seen:
            continue
        if len(recipients) >= MAX_EMAIL_RECIPIENTS:
            raise AppSettingsError(
                "TOO_MANY_RECIPIENTS",
                f"收件人最多 {MAX_EMAIL_RECIPIENTS} 个。",
            )
        seen.add(key)
        recipients.append(normalized)
    return recipients


def parse_monthly_budget(raw: str) -> Decimal:
    try:
        value = Decimal(raw.strip())
    except (InvalidOperation, ValueError) as exc:
        raise AppSettingsError(
            "INVALID_MONTHLY_BUDGET", "月度预算必须是大于 0 的数字。"
        ) from exc
    if not value.is_finite() or value <= 0:
        raise AppSettingsError(
            "INVALID_MONTHLY_BUDGET", "月度预算必须是大于 0 的数字。"
        )
    quantized = value.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)
    if quantized <= 0:
        raise AppSettingsError(
            "INVALID_MONTHLY_BUDGET", "月度预算至少为 0.01 美元。"
        )
    return quantized


def format_recipients(row: AppSettings | list[str]) -> str:
    recipients = row.email_recipients_json if isinstance(row, AppSettings) else row
    return "\n".join(str(value) for value in recipients)
