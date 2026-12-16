import asyncio
import calendar
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from researchflow.config import Settings
from researchflow.enums import WatchStatus
from researchflow.models import Run, Watch
from researchflow.runtime import Services
from researchflow.services.budget import BudgetExceeded
from researchflow.services.runs import RunError, create_delta_run

logger = logging.getLogger(__name__)

FREQUENCIES = {"daily", "weekly", "monthly"}
WEEKDAYS = {
    "MON": 0,
    "TUE": 1,
    "WED": 2,
    "THU": 3,
    "FRI": 4,
    "SAT": 5,
    "SUN": 6,
}
DEFAULT_SCHEDULE = {
    "frequency": "weekly",
    "day": "SUN",
    "time": "20:00",
    "timezone": "Asia/Shanghai",
    "catch_up": False,
}
SCHEDULER_SKIP_CODES = {
    "DELTA_REQUIRES_BASELINE",
    "MONTHLY_BUDGET_EXHAUSTED",
    "PLAN_NOT_APPROVED",
    "RUN_IN_PROGRESS",
    "SCHEMA_NOT_ACTIVE",
    "WATCH_ARCHIVED",
    "WATCH_NOT_ACTIVE",
}


@dataclass(frozen=True)
class ScheduleSpec:
    frequency: str
    day: str
    at: time
    timezone: ZoneInfo
    catch_up: bool


def _month_start(year: int, month: int, day: int, at: time, tz: ZoneInfo) -> datetime:
    last_day = calendar.monthrange(year, month)[1]
    return datetime(year, month, min(day, last_day), at.hour, at.minute, tzinfo=tz)


def _previous_month(year: int, month: int) -> tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def parse_schedule(raw: dict | None) -> ScheduleSpec:
    values = {**DEFAULT_SCHEDULE, **(raw or {})}
    frequency = str(values.get("frequency", "weekly")).lower()
    if frequency not in FREQUENCIES:
        raise ValueError("UNSUPPORTED_FREQUENCY")
    day = str(values.get("day", "SUN")).upper()
    if frequency == "weekly":
        if day not in WEEKDAYS:
            raise ValueError("INVALID_WEEKDAY")
    elif frequency == "monthly":
        if not day.isdigit() or not 1 <= int(day) <= 31:
            raise ValueError("INVALID_MONTH_DAY")
        day = str(int(day))
    else:
        day = "SUN"

    raw_time = str(values.get("time", "20:00"))
    try:
        hour_text, minute_text = raw_time.split(":")
        hour, minute = int(hour_text), int(minute_text)
        if len(hour_text) != 2 or len(minute_text) != 2:
            raise ValueError
        at = time(hour, minute)
    except (TypeError, ValueError):
        raise ValueError("INVALID_TIME") from None

    timezone_name = str(values.get("timezone", "Asia/Shanghai"))
    try:
        tz = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("UNSUPPORTED_TIMEZONE") from None
    return ScheduleSpec(
        frequency=frequency,
        day=day,
        at=at,
        timezone=tz,
        catch_up=bool(values.get("catch_up", False)),
    )


def latest_occurrence(spec: ScheduleSpec, now: datetime) -> datetime:
    """Most recent scheduled wall-clock time at or before ``now``."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    local_now = now.astimezone(spec.timezone)

    if spec.frequency == "daily":
        candidate = datetime.combine(
            local_now.date(), spec.at, tzinfo=spec.timezone
        )
        if candidate > local_now:
            candidate -= timedelta(days=1)
        return candidate

    if spec.frequency == "weekly":
        days_since = (local_now.weekday() - WEEKDAYS[spec.day]) % 7
        candidate = datetime.combine(
            local_now.date() - timedelta(days=days_since),
            spec.at,
            tzinfo=spec.timezone,
        )
        if candidate > local_now:
            candidate -= timedelta(days=7)
        return candidate

    day = int(spec.day)
    year, month = local_now.year, local_now.month
    candidate = _month_start(year, month, day, spec.at, spec.timezone)
    if candidate > local_now:
        year, month = _previous_month(year, month)
        candidate = _month_start(year, month, day, spec.at, spec.timezone)
    return candidate


def next_occurrence(spec: ScheduleSpec, now: datetime) -> datetime:
    latest = latest_occurrence(spec, now)
    if spec.frequency == "daily":
        return latest + timedelta(days=1)
    if spec.frequency == "weekly":
        return latest + timedelta(days=7)
    next_year, next_month = _next_month(latest.year, latest.month)
    return _month_start(
        next_year, next_month, int(spec.day), spec.at, spec.timezone
    )


def due_occurrence(
    spec: ScheduleSpec, now: datetime, *, grace_seconds: int
) -> datetime | None:
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    latest = latest_occurrence(spec, now)
    age_seconds = (now.astimezone(UTC) - latest.astimezone(UTC)).total_seconds()
    if age_seconds <= max(0, grace_seconds):
        return latest
    if spec.catch_up:
        return latest
    return None


def scheduled_idempotency_key(watch_id: uuid.UUID, occurrence: datetime) -> str:
    stamp = occurrence.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"sched:{watch_id}:{stamp}:DELTA"


async def enqueue_due_runs(
    session_factory: async_sessionmaker[AsyncSession],
    services: Services,
    *,
    now: datetime | None = None,
) -> list[uuid.UUID]:
    """Create at most one scheduled DELTA per Watch and occurrence.

    Only ACTIVE watches are considered. An existing Run with the same
    idempotency key absorbs retries, and RUN_IN_PROGRESS skips the tick while
    another run still owns the Watch.
    """
    current_time = now or datetime.now(UTC)
    settings: Settings = services.settings
    async with session_factory() as session:
        watch_ids = list(
            await session.scalars(
                select(Watch.id)
                .where(Watch.status == WatchStatus.ACTIVE.value)
                .order_by(Watch.created_at)
            )
        )

    created: list[uuid.UUID] = []
    for watch_id in watch_ids:
        async with session_factory() as session:
            watch = await session.get(Watch, watch_id)
            if watch is None or watch.status != WatchStatus.ACTIVE.value:
                continue
            try:
                spec = parse_schedule(watch.schedule_json)
                occurrence = due_occurrence(
                    spec,
                    current_time,
                    grace_seconds=settings.scheduler_grace_seconds,
                )
            except ValueError:
                logger.warning("invalid schedule for watch %s", watch_id)
                continue
            if occurrence is None:
                continue
            key = scheduled_idempotency_key(watch_id, occurrence)
            existing = await session.scalar(
                select(Run.id).where(
                    Run.watch_id == watch_id,
                    Run.idempotency_key == key,
                )
            )
            if existing is not None:
                continue
            try:
                run = await create_delta_run(
                    session,
                    watch,
                    idempotency_key=key,
                    trigger_type="SCHEDULE",
                    screen_model=settings.deepseek_flash_model,
                    settings=settings,
                )
            except RunError as exc:
                if exc.code not in SCHEDULER_SKIP_CODES:
                    logger.warning(
                        "scheduled DELTA skipped for watch %s: %s", watch_id, exc.code
                    )
                continue
            except BudgetExceeded as exc:
                logger.warning(
                    "scheduled DELTA skipped for watch %s: %s", watch_id, exc.code
                )
                continue
            created.append(run.id)
            logger.info(
                "scheduled DELTA run %s for watch %s (%s)",
                run.id,
                watch_id,
                occurrence.isoformat(),
            )
    return created


async def run_scheduler(
    session_factory: async_sessionmaker[AsyncSession],
    services: Services,
) -> None:
    interval = max(10, services.settings.scheduler_interval_seconds)
    logger.info("scheduler started (interval=%ss)", interval)
    while True:
        try:
            await enqueue_due_runs(session_factory, services)
        except Exception:
            logger.exception("scheduler tick failed; continuing")
        await asyncio.sleep(interval)
