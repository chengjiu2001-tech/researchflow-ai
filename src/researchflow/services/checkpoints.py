import uuid
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.enums import RunStatus, SourceRunStatus
from researchflow.models import (
    DatasetVersion,
    PlanVersion,
    Run,
    RunSource,
    SourceCheckpoint,
    Watch,
    utcnow,
)
from researchflow.services.compiler import PlanDraft, SourceQuery
from researchflow.services.identity import content_hash

SUCCESSFUL_RUN_STATUSES = (
    RunStatus.COMPLETED.value,
    RunStatus.COMPLETED_WITH_WARNINGS.value,
)


def today_utc() -> date:
    return datetime.now(UTC).date()


def checkpoint_query_hash(query: SourceQuery, plan: PlanDraft) -> str:
    """Stable identity for one plan/source query, independent of its window."""
    return content_hash(
        {
            "query": query.query,
            "from": plan.time_range.from_.isoformat()
            if plan.time_range.from_
            else None,
            "to": plan.time_range.to.isoformat() if plan.time_range.to else None,
        }
    )


async def get_checkpoint(
    session: AsyncSession,
    watch_id: uuid.UUID,
    source: str,
    query_hash: str,
) -> SourceCheckpoint | None:
    return await session.scalar(
        select(SourceCheckpoint).where(
            SourceCheckpoint.watch_id == watch_id,
            SourceCheckpoint.source == source,
            SourceCheckpoint.query_hash == query_hash,
        )
    )


async def _latest_coverage_date(session: AsyncSession, watch_id: uuid.UUID) -> date | None:
    rows = (
        await session.execute(
            select(RunSource.window_to, Run.finished_at)
            .join(Run, Run.id == RunSource.run_id)
            .where(
                Run.watch_id == watch_id,
                RunSource.status == SourceRunStatus.SUCCEEDED.value,
                Run.status.in_(SUCCESSFUL_RUN_STATUSES),
            )
            .order_by(Run.finished_at.desc().nullslast())
            .limit(20)
        )
    ).all()
    for window_to, finished_at in rows:
        if window_to is not None:
            return window_to
        if finished_at is not None:
            return finished_at.date()
    dataset_created_at = await session.scalar(
        select(DatasetVersion.created_at)
        .where(DatasetVersion.watch_id == watch_id)
        .order_by(DatasetVersion.created_at.desc())
        .limit(1)
    )
    return dataset_created_at.date() if dataset_created_at else None


async def seed_checkpoint_if_missing(
    session: AsyncSession,
    watch_id: uuid.UUID,
    plan: PlanVersion,
    draft: PlanDraft,
    query: SourceQuery,
    *,
    overlap_days: int,
    fallback: date | None = None,
) -> SourceCheckpoint:
    """Seed a DELTA checkpoint for a watch that predates checkpoint tracking.

    Existing watches have no checkpoint row. Their last successful baseline
    coverage (or the newest dataset) is the safest starting point; only the
    overlap window is queried again and known papers are skipped.
    """
    query_hash = checkpoint_query_hash(query, draft)
    checkpoint = await get_checkpoint(session, watch_id, query.source, query_hash)
    if checkpoint is not None:
        return checkpoint
    seed_date = (
        await _latest_coverage_date(session, watch_id)
        or fallback
        or today_utc()
    )
    checkpoint = SourceCheckpoint(
        watch_id=watch_id,
        source=query.source,
        query_hash=query_hash,
        plan_version_id=plan.id,
        high_watermark=seed_date,
        overlap_days=overlap_days,
    )
    session.add(checkpoint)
    await session.flush()
    return checkpoint


async def reset_checkpoints_for_plan(
    session: AsyncSession,
    watch: Watch,
    plan: PlanVersion,
    *,
    overlap_days: int,
    high_watermark: date | None = None,
) -> list[SourceCheckpoint]:
    """Start a changed plan at the current boundary.

    FUTURE_ONLY and RESCREEN_EXISTING both avoid silently refetching the whole
    plan history under new query semantics. The explicit rescreen run is the
    only path that re-evaluates existing auto decisions.
    """
    draft = PlanDraft.model_validate(plan.plan_json)
    boundary = high_watermark or today_utc()
    checkpoints: list[SourceCheckpoint] = []
    seen: set[tuple[str, str]] = set()
    for query in draft.source_queries:
        query_hash = checkpoint_query_hash(query, draft)
        key = (query.source, query_hash)
        if key in seen:
            continue
        seen.add(key)
        checkpoint = await get_checkpoint(
            session, watch.id, query.source, query_hash
        )
        if checkpoint is None:
            checkpoint = SourceCheckpoint(
                watch_id=watch.id,
                source=query.source,
                query_hash=query_hash,
                plan_version_id=plan.id,
                high_watermark=boundary,
                overlap_days=overlap_days,
            )
            session.add(checkpoint)
        else:
            checkpoint.plan_version_id = plan.id
            checkpoint.high_watermark = boundary
            checkpoint.overlap_days = overlap_days
        await session.flush()
        checkpoints.append(checkpoint)
    return checkpoints


async def advance_checkpoint(
    session: AsyncSession,
    *,
    watch_id: uuid.UUID,
    plan_version_id: uuid.UUID,
    source: str,
    query_hash: str,
    high_watermark: date,
    overlap_days: int,
) -> SourceCheckpoint:
    checkpoint = await get_checkpoint(session, watch_id, source, query_hash)
    if checkpoint is None:
        checkpoint = SourceCheckpoint(
            watch_id=watch_id,
            source=source,
            query_hash=query_hash,
            plan_version_id=plan_version_id,
            high_watermark=high_watermark,
            overlap_days=overlap_days,
        )
        session.add(checkpoint)
    else:
        checkpoint.plan_version_id = plan_version_id
        checkpoint.high_watermark = max(checkpoint.high_watermark, high_watermark)
        checkpoint.overlap_days = overlap_days
    checkpoint.last_success_at = utcnow()
    await session.flush()
    return checkpoint


def delta_window(
    checkpoint: SourceCheckpoint,
    *,
    upper_bound: date,
    source_lag_days: int,
) -> tuple[date, date] | None:
    """Return the inclusive DELTA window, or None when the range is empty."""
    from_date = checkpoint.high_watermark - timedelta(
        days=max(0, checkpoint.overlap_days)
    )
    to_date = upper_bound - timedelta(days=max(0, source_lag_days))
    if to_date < from_date:
        return None
    return from_date, to_date
