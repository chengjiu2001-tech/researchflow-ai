import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.config import Settings
from researchflow.enums import JobStatus
from researchflow.models import Job, ModelCall, Run, utcnow
from researchflow.services.app_settings import get_or_create_app_settings
from researchflow.state import TERMINAL_RUN_STATUSES

logger = logging.getLogger(__name__)
BUDGET_LOCK_KEY = 73300120261028
MONTHLY_BUDGET_MESSAGE = (
    "月度预算不足，未创建本次工作。请到设置页调整月度上限。"
)
SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class BudgetSnapshot:
    enabled: bool
    period: str
    start_at: datetime
    end_at: datetime
    limit_usd: Decimal
    spent_usd: Decimal
    reserved_run_usd: Decimal
    reserved_plan_usd: Decimal
    requested_usd: Decimal | None = None

    @property
    def reserved_usd(self) -> Decimal:
        return self.reserved_run_usd + self.reserved_plan_usd

    @property
    def committed_usd(self) -> Decimal:
        return self.spent_usd + self.reserved_usd

    @property
    def available_usd(self) -> Decimal:
        return max(self.limit_usd - self.committed_usd, Decimal("0"))

    @property
    def overage_usd(self) -> Decimal:
        return max(self.committed_usd - self.limit_usd, Decimal("0"))

    def with_request(self, requested: Decimal) -> "BudgetSnapshot":
        return replace(self, requested_usd=requested)

    def as_dict(self, include_request: bool = False) -> dict:
        values = {
            "enabled": self.enabled,
            "period": self.period,
            "limit_usd": money_str(self.limit_usd),
            "spent_usd": money_str(self.spent_usd),
            "reserved_usd": money_str(self.reserved_usd),
            "committed_usd": money_str(self.committed_usd),
            "available_usd": money_str(self.available_usd),
            "overage_usd": money_str(self.overage_usd),
        }
        if include_request:
            values["requested_usd"] = (
                money_str(self.requested_usd)
                if self.requested_usd is not None
                else None
            )
        return values


class BudgetExceeded(RuntimeError):
    code = "MONTHLY_BUDGET_EXHAUSTED"
    message = MONTHLY_BUDGET_MESSAGE

    def __init__(self, snapshot: BudgetSnapshot) -> None:
        super().__init__(self.message)
        self.snapshot = snapshot
        self.details = {"budget": snapshot.as_dict(include_request=True)}


def money_str(value: Decimal | int | float | None, places: int = 2) -> str:
    amount = value if isinstance(value, Decimal) else Decimal(str(value or 0))
    quantum = Decimal(1).scaleb(-places)
    return f"{amount.quantize(quantum, rounding=ROUND_HALF_UP):.{places}f}"


def budget_period(now: datetime | None = None) -> tuple[str, datetime, datetime]:
    current = now or utcnow()
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    local = current.astimezone(SHANGHAI)
    start_local = datetime(local.year, local.month, 1, tzinfo=SHANGHAI)
    if local.month == 12:
        end_local = datetime(local.year + 1, 1, 1, tzinfo=SHANGHAI)
    else:
        end_local = datetime(local.year, local.month + 1, 1, tzinfo=SHANGHAI)
    period = f"{local.year:04d}-{local.month:02d}"
    return period, start_local.astimezone(UTC), end_local.astimezone(UTC)


async def acquire_budget_lock(session: AsyncSession) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": BUDGET_LOCK_KEY},
    )


async def build_budget_snapshot(
    session: AsyncSession,
    config: Settings,
    *,
    now: datetime | None = None,
) -> BudgetSnapshot:
    app_settings = await get_or_create_app_settings(session)
    period, start_at, end_at = budget_period(now)

    spent = await session.scalar(
        select(func.coalesce(func.sum(ModelCall.cost_usd), 0)).where(
            ModelCall.created_at >= start_at,
            ModelCall.created_at < end_at,
        )
    )
    run_reserve = await session.scalar(
        select(
            func.coalesce(
                func.sum(
                    func.greatest(
                        Run.budget_limit_usd - Run.actual_cost_usd,
                        0,
                    )
                ),
                0,
            )
        ).where(~Run.status.in_(TERMINAL_RUN_STATUSES))
    )
    plan_job_count = await session.scalar(
        select(func.count(Job.id)).where(
            Job.kind == "generate_plan",
            Job.status.in_(
                [JobStatus.PENDING.value, JobStatus.RUNNING.value]
            ),
        )
    )
    spent_usd = Decimal(str(spent or 0))
    reserved_run_usd = Decimal(str(run_reserve or 0))
    reserved_plan_usd = Decimal(plan_job_count or 0) * (
        config.plan_generation_reserve_usd
    )
    return BudgetSnapshot(
        enabled=bool(app_settings.monthly_budget_enabled),
        period=period,
        start_at=start_at,
        end_at=end_at,
        limit_usd=Decimal(app_settings.monthly_budget_usd),
        spent_usd=spent_usd,
        reserved_run_usd=reserved_run_usd,
        reserved_plan_usd=reserved_plan_usd,
    )


def ensure_within_budget(
    snapshot: BudgetSnapshot,
    requested_usd: Decimal,
    *,
    source: str = "unknown",
) -> None:
    if requested_usd < 0:
        raise ValueError("requested_usd must be non-negative")
    if not snapshot.enabled or requested_usd == 0:
        return
    if snapshot.committed_usd + requested_usd > snapshot.limit_usd:
        logger.warning(
            "monthly budget blocked source=%s code=%s period=%s "
            "requested_usd=%s committed_usd=%s limit_usd=%s",
            source,
            BudgetExceeded.code,
            snapshot.period,
            money_str(requested_usd),
            money_str(snapshot.committed_usd),
            money_str(snapshot.limit_usd),
        )
        raise BudgetExceeded(snapshot.with_request(requested_usd))


def budget_alert_threshold(snapshot: BudgetSnapshot) -> int | None:
    if not snapshot.enabled:
        return None
    if snapshot.committed_usd >= snapshot.limit_usd:
        return 100
    if snapshot.committed_usd >= snapshot.limit_usd * Decimal("0.8"):
        return 80
    return None
