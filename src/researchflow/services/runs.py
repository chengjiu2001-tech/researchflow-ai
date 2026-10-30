import logging
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation
from time import perf_counter

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.config import Settings
from researchflow.connectors.base import AcademicConnector, SearchSpec
from researchflow.enums import (
    DecisionSource,
    JobStatus,
    PlanStatus,
    RunMode,
    RunStatus,
    SchemaStatus,
    ScreeningStatus,
    SourceRunStatus,
    StageStatus,
    WatchStatus,
)
from researchflow.llm.screen_agent import SCREEN_MODEL, SCREEN_PROMPT_VERSION
from researchflow.models import (
    Job,
    PlanVersion,
    Run,
    RunPaper,
    RunSource,
    RunStage,
    SchemaVersion,
    SourceCallLog,
    SourceCheckpoint,
    Watch,
    WatchPaper,
    utcnow,
)
from researchflow.runtime import Services
from researchflow.services.budget import (
    BudgetExceeded,
    acquire_budget_lock,
    build_budget_snapshot,
    ensure_within_budget,
)
from researchflow.services.checkpoints import (
    advance_checkpoint,
    checkpoint_query_hash,
    delta_window,
    seed_checkpoint_if_missing,
    today_utc,
)
from researchflow.services.ingest import IdentityConflict, ingest_source_paper
from researchflow.services.screening import append_warning, run_screening
from researchflow.state import TERMINAL_RUN_STATUSES, assert_run_transition

logger = logging.getLogger(__name__)

RUN_STAGE_NAMES = (
    "RETRIEVING",
    "NORMALIZING",
    "SCREENING",
    "EXTRACTING",
    "VERIFYING",
    "PUBLISHING",
)
DEFAULT_BASELINE_BUDGET_USD = Decimal("10.00")
DEFAULT_DELTA_BUDGET_USD = Decimal("3.00")
ORPHANED_RUN_ERROR = "worker lease expired; run recovered as failed"
RETRYABLE_WATCH_PAPER_STATUSES = {
    ScreeningStatus.PENDING.value,
    ScreeningStatus.FAILED.value,
}


def _split_candidate_cap(cap: int, source_count: int) -> list[int]:
    """Split the aggregate candidate cap evenly across configured sources."""
    if source_count <= 0:
        return []
    normalized_cap = max(0, cap)
    base, remainder = divmod(normalized_cap, source_count)
    return [base + (1 if index < remainder else 0) for index in range(source_count)]


class RunError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _resolve_baseline_budget(value: object) -> Decimal:
    try:
        budget = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise RunError("INVALID_BUDGET") from exc
    if not budget.is_finite() or budget < 0:
        raise RunError("INVALID_BUDGET")
    return budget


async def create_run(
    session: AsyncSession,
    watch: Watch,
    *,
    mode: RunMode = RunMode.BASELINE,
    budget_limit_usd: Decimal | None = None,
    idempotency_key: str | None = None,
    trigger_type: str = "MANUAL",
    screen_model: str = SCREEN_MODEL,
    screen_prompt_version: str = SCREEN_PROMPT_VERSION,
    settings: Settings | None = None,
) -> Run:
    if mode not in {RunMode.BASELINE, RunMode.DELTA}:
        raise RunError("UNSUPPORTED_RUN_MODE")

    # Monthly budget lock precedes the Watch lock. Legacy direct callers omit
    # settings and therefore keep the pre-budget behavior.
    if settings is not None:
        await acquire_budget_lock(session)

    # Ignore the caller's possibly stale Watch for every decision. Lock the
    # row (FOR NO KEY UPDATE, compatible with paid-call FK key-share locks)
    # and refresh it, holding the lock through commit.
    watch_id = watch.id
    locked_watch = await session.scalar(
        select(Watch)
        .where(Watch.id == watch_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if locked_watch is None:
        await session.rollback()
        raise RunError("WATCH_NOT_FOUND")

    # A replayed creation returns its original Run even if the Watch moved to
    # ARCHIVED/PAUSED after that Run was created. Lifecycle checks apply only
    # to a new Run.
    if idempotency_key:
        existing = await session.scalar(
            select(Run).where(
                Run.watch_id == locked_watch.id,
                Run.idempotency_key == idempotency_key,
            )
        )
        if existing is not None:
            await session.commit()
            return existing

    if locked_watch.status == WatchStatus.ARCHIVED.value:
        await session.rollback()
        raise RunError("WATCH_ARCHIVED")
    if locked_watch.status != WatchStatus.ACTIVE.value:
        await session.rollback()
        raise RunError("WATCH_NOT_ACTIVE")

    budget_config = locked_watch.budget_json or {}
    if budget_limit_usd is not None:
        raw_budget = budget_limit_usd
    elif mode == RunMode.DELTA:
        if "delta_usd" in budget_config:
            raw_budget = budget_config["delta_usd"]
        elif "weekly_usd" in budget_config:
            raw_budget = budget_config["weekly_usd"]
        else:
            raw_budget = DEFAULT_DELTA_BUDGET_USD
    else:
        raw_budget = budget_config.get(
            "baseline_usd", DEFAULT_BASELINE_BUDGET_USD
        )
    try:
        resolved_budget = _resolve_baseline_budget(raw_budget)
    except RunError:
        await session.rollback()
        raise

    active = await session.scalar(
        select(Run).where(
            Run.watch_id == locked_watch.id,
            Run.status.not_in(TERMINAL_RUN_STATUSES),
        )
    )
    if active is not None:
        await session.rollback()
        raise RunError("RUN_IN_PROGRESS")

    if (
        locked_watch.active_plan_version_id is None
        or locked_watch.active_schema_version_id is None
    ):
        await session.rollback()
        raise RunError("PLAN_NOT_APPROVED")
    plan = await session.scalar(
        select(PlanVersion)
        .where(PlanVersion.id == locked_watch.active_plan_version_id)
        .execution_options(populate_existing=True)
    )
    schema = await session.scalar(
        select(SchemaVersion)
        .where(SchemaVersion.id == locked_watch.active_schema_version_id)
        .execution_options(populate_existing=True)
    )
    if plan is None or plan.status != PlanStatus.ACTIVE.value:
        await session.rollback()
        raise RunError("PLAN_NOT_APPROVED")
    if schema is None or schema.status != SchemaStatus.ACTIVE.value:
        await session.rollback()
        raise RunError("SCHEMA_NOT_ACTIVE")

    if mode == RunMode.DELTA:
        existing_checkpoint = await session.scalar(
            select(SourceCheckpoint.id)
            .where(SourceCheckpoint.watch_id == locked_watch.id)
            .limit(1)
        )
        if existing_checkpoint is None and locked_watch.current_dataset_version_id is None:
            await session.rollback()
            raise RunError("DELTA_REQUIRES_BASELINE")

    if settings is not None:
        snapshot = await build_budget_snapshot(session, settings)
        try:
            ensure_within_budget(snapshot, resolved_budget, source="run")
        except BudgetExceeded:
            await session.rollback()
            raise

    # Settings are resolved by the runner. The plan/schema/model snapshot keeps
    # a queued run stable if the Watch is edited before the worker starts.
    run = Run(
        watch_id=locked_watch.id,
        mode=mode.value,
        plan_version_id=plan.id,
        schema_version_id=schema.id,
        budget_limit_usd=resolved_budget,
        snapshot_json={
            "plan": plan.plan_json,
            "schema": schema.fields_json,
            "models": {"screen": screen_model},
            "prompts": {"screen": screen_prompt_version},
        },
        idempotency_key=idempotency_key,
        trigger_type=trigger_type,
    )
    session.add(run)
    await session.flush()
    for stage_name in RUN_STAGE_NAMES:
        session.add(RunStage(run_id=run.id, stage=stage_name))
    session.add(
        Job(
            # Kept for compatibility with existing queued jobs and recovery.
            kind="execute_baseline",
            payload={"run_id": str(run.id)},
            max_attempts=1,
        )
    )
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        if idempotency_key:
            existing = await session.scalar(
                select(Run).where(
                    Run.watch_id == watch_id, Run.idempotency_key == idempotency_key
                )
            )
            if existing is not None:
                return existing
        raise RunError("RUN_ALREADY_CREATED") from exc
    await session.refresh(run)
    return run


async def create_baseline_run(
    session: AsyncSession,
    watch: Watch,
    *,
    budget_limit_usd: Decimal | None = None,
    idempotency_key: str | None = None,
    trigger_type: str = "MANUAL",
    screen_model: str = SCREEN_MODEL,
    screen_prompt_version: str = SCREEN_PROMPT_VERSION,
    settings: Settings | None = None,
) -> Run:
    return await create_run(
        session,
        watch,
        mode=RunMode.BASELINE,
        budget_limit_usd=budget_limit_usd,
        idempotency_key=idempotency_key,
        trigger_type=trigger_type,
        screen_model=screen_model,
        screen_prompt_version=screen_prompt_version,
        settings=settings,
    )


async def create_delta_run(
    session: AsyncSession,
    watch: Watch,
    *,
    budget_limit_usd: Decimal | None = None,
    idempotency_key: str | None = None,
    trigger_type: str = "MANUAL",
    screen_model: str = SCREEN_MODEL,
    screen_prompt_version: str = SCREEN_PROMPT_VERSION,
    settings: Settings | None = None,
) -> Run:
    return await create_run(
        session,
        watch,
        mode=RunMode.DELTA,
        budget_limit_usd=budget_limit_usd,
        idempotency_key=idempotency_key,
        trigger_type=trigger_type,
        screen_model=screen_model,
        screen_prompt_version=screen_prompt_version,
        settings=settings,
    )


async def mark_run_failed(
    session: AsyncSession, run_id: uuid.UUID, error: str
) -> Run | None:
    await session.rollback()
    run = await session.get(Run, run_id)
    if run is None or run.status in TERMINAL_RUN_STATUSES:
        return run
    running_stages = (
        await session.scalars(
            select(RunStage).where(
                RunStage.run_id == run.id,
                RunStage.status == StageStatus.RUNNING.value,
            )
        )
    ).all()
    for stage in running_stages:
        stage.status = StageStatus.FAILED.value
        stage.finished_at = utcnow()
        stage.error_class = "RunFailure"
        stage.error_detail = error[:2000]
    running_sources = (
        await session.scalars(
            select(RunSource).where(
                RunSource.run_id == run.id,
                RunSource.status == SourceRunStatus.RUNNING.value,
            )
        )
    ).all()
    for source in running_sources:
        source.status = SourceRunStatus.FAILED.value
        source.coverage_gap_json = {"error": error[:2000]}
    assert_run_transition(run.status, RunStatus.FAILED.value)
    run.status = RunStatus.FAILED.value
    run.finished_at = utcnow()
    append_warning(run, "RUN_FAILED", error[:500])
    await session.commit()
    return run


def _job_has_live_owner(job: Job | None, now: datetime) -> bool:
    if job is None:
        return False
    if job.status == JobStatus.PENDING.value:
        return True
    if job.status != JobStatus.RUNNING.value:
        return False
    if job.lease_until is not None and job.lease_until > now:
        return True
    if job.lease_until is not None and job.attempts < job.max_attempts:
        # The queue's normal lease sweep will requeue this job.
        return True
    return False


async def reconcile_orphaned_runs(
    session: AsyncSession, *, now: datetime | None = None
) -> list[uuid.UUID]:
    """Fail baseline Runs whose worker Job can no longer still be running.

    Phase 0-1 does not resume or retry interrupted paid batches. This recovery
    only terminalizes the orphaned Run so the Watch is no longer wedged.
    """
    current_time = now or utcnow()
    runs = list(
        await session.scalars(
            select(Run).where(Run.status.not_in(TERMINAL_RUN_STATUSES))
        )
    )
    if not runs:
        return []

    run_ids = {run.id for run in runs}
    run_ids_by_text = {str(run_id): run_id for run_id in run_ids}
    jobs = list(
        await session.scalars(
            select(Job)
            .where(
                Job.kind == "execute_baseline",
                Job.payload["run_id"].astext.in_(list(run_ids_by_text)),
            )
            .order_by(Job.created_at)
        )
    )
    jobs_by_run: dict[uuid.UUID, Job] = {}
    for job in jobs:
        raw_run_id = job.payload.get("run_id") if job.payload else None
        try:
            job_run_id = uuid.UUID(str(raw_run_id))
        except (TypeError, ValueError):
            continue
        if job_run_id not in run_ids:
            continue
        existing = jobs_by_run.get(job_run_id)
        if existing is None or job.created_at >= existing.created_at:
            jobs_by_run[job_run_id] = job

    candidate_ids = [
        run_id
        for run_id in run_ids_by_text.values()
        if not _job_has_live_owner(jobs_by_run.get(run_id), current_time)
    ]

    recovered: list[uuid.UUID] = []
    for run_id in candidate_ids:
        try:
            failed = await mark_run_failed(session, run_id, ORPHANED_RUN_ERROR)
        except Exception:
            # Keep sweeping: each successful recovery commits independently.
            await session.rollback()
            logger.exception("failed to recover orphaned run %s", run_id)
            continue
        if failed is not None and failed.status == RunStatus.FAILED.value:
            recovered.append(run_id)
    return recovered


class BaselineRunner:
    def __init__(self, services: Services) -> None:
        self.services = services

    async def _stage(self, session: AsyncSession, run_id: uuid.UUID, name: str) -> RunStage:
        stage = await session.scalar(
            select(RunStage).where(
                RunStage.run_id == run_id, RunStage.stage == name
            )
        )
        if stage is None:
            raise RuntimeError(f"run stage missing: {name}")
        return stage

    async def _reload_run(self, session: AsyncSession, run_id: uuid.UUID) -> Run | None:
        return await session.scalar(
            select(Run)
            .where(Run.id == run_id)
            .execution_options(populate_existing=True)
        )

    async def _transition(
        self, session: AsyncSession, run: Run, target: RunStatus
    ) -> None:
        assert_run_transition(run.status, target.value)
        run.status = target.value
        if target in {
            RunStatus.COMPLETED,
            RunStatus.COMPLETED_WITH_WARNINGS,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        }:
            run.finished_at = utcnow()
        await session.commit()

    async def _start_stage(
        self, session: AsyncSession, run: Run, name: str
    ) -> None:
        stage = await self._stage(session, run.id, name)
        stage.status = StageStatus.RUNNING.value
        stage.attempts += 1
        stage.started_at = utcnow()
        await session.commit()

    async def _finish_stage(
        self,
        session: AsyncSession,
        run: Run,
        name: str,
        status: StageStatus,
        error: str | None = None,
    ) -> None:
        stage = await self._stage(session, run.id, name)
        stage.status = status.value
        stage.finished_at = utcnow()
        if error:
            stage.error_class = "RunError"
            stage.error_detail = error[:2000]
        await session.commit()

    async def _retrieve(
        self, session: AsyncSession, run: Run, watch: Watch
    ) -> bool:
        from researchflow.services.compiler import PlanDraft

        plan = PlanDraft.model_validate(run.snapshot_json["plan"])
        run_id = run.id
        watch_id = watch.id
        settings: Settings = self.services.settings
        is_delta = run.mode == RunMode.DELTA.value
        cap = max(
            0,
            settings.delta_candidate_cap
            if is_delta
            else settings.baseline_candidate_cap,
        )
        overlap_days = max(0, settings.delta_overlap_days)
        today = today_utc()
        plan_upper = plan.time_range.to
        upper_bound = min(today, plan_upper) if plan_upper else today
        candidate_count = 0
        any_success = False
        seen_queries: set[tuple] = set()

        unique_queries: list[tuple] = []
        for query in plan.source_queries:
            query_key = (
                query.source,
                query.query,
                plan.time_range.from_,
                plan.time_range.to,
            )
            if query_key in seen_queries:
                append_warning(
                    run,
                    "DUPLICATE_QUERY",
                    f"skipped duplicate {query.source}:{query.query}",
                )
                continue
            seen_queries.add(query_key)
            connector: AcademicConnector | None = self.services.connectors.get(
                query.source
            )
            unique_queries.append(
                (query, connector, query_key, checkpoint_query_hash(query, plan))
            )
            if connector is None:
                append_warning(
                    run, "SOURCE_NOT_CONFIGURED", f"{query.source} has no connector"
                )

        # Reserve a share for every configured source. A successful first
        # source can therefore no longer consume the whole candidate cap and
        # starve later sources. With cap=600 and two sources, each gets 300.
        configured_queries = [item for item in unique_queries if item[1] is not None]
        quotas = _split_candidate_cap(cap, len(configured_queries))
        quota_by_query = {
            query_key: quota
            for (_, _, query_key, _), quota in zip(
                configured_queries, quotas, strict=True
            )
        }

        def make_source(
            query,
            query_hash: str,
            status: SourceRunStatus,
            gap: dict,
            *,
            window_from,
            window_to,
        ) -> RunSource:
            return RunSource(
                run_id=run_id,
                source=query.source,
                query_hash=query_hash,
                window_from=window_from,
                window_to=window_to,
                status=status.value,
                coverage_gap_json=gap,
            )

        for query, connector, query_key, query_hash in unique_queries:
            if connector is None:
                session.add(
                    make_source(
                        query,
                        query_hash,
                        SourceRunStatus.SKIPPED,
                        {"reason": "CONNECTOR_NOT_CONFIGURED"},
                        window_from=plan.time_range.from_,
                        window_to=upper_bound,
                    )
                )
                await session.commit()
                continue

            window_from = plan.time_range.from_
            window_to = upper_bound
            checkpoint: SourceCheckpoint | None = None
            if run.mode == RunMode.DELTA.value:
                checkpoint = await seed_checkpoint_if_missing(
                    session,
                    watch_id,
                    await session.get(PlanVersion, run.plan_version_id),
                    plan,
                    query,
                    overlap_days=overlap_days,
                    fallback=today,
                )
                overlap_days = max(0, checkpoint.overlap_days)
                if (
                    plan.time_range.to is not None
                    and checkpoint.high_watermark >= plan.time_range.to
                ):
                    session.add(
                        make_source(
                            query,
                            query_hash,
                            SourceRunStatus.SKIPPED,
                            {
                                "reason": "PLAN_WINDOW_COVERED",
                                "high_watermark": checkpoint.high_watermark.isoformat(),
                            },
                            window_from=plan.time_range.to,
                            window_to=plan.time_range.to,
                        )
                    )
                    append_warning(
                        run,
                        "PLAN_WINDOW_COVERED",
                        f"{query.source}: plan upper bound already covered",
                    )
                    any_success = True
                    await session.commit()
                    continue
                window = delta_window(
                    checkpoint,
                    upper_bound=upper_bound,
                    source_lag_days=settings.delta_source_lag_days,
                )
                if window is None:
                    session.add(
                        make_source(
                            query,
                            query_hash,
                            SourceRunStatus.SKIPPED,
                            {
                                "reason": "DELTA_WINDOW_EMPTY",
                                "high_watermark": checkpoint.high_watermark.isoformat(),
                            },
                            window_from=checkpoint.high_watermark,
                            window_to=upper_bound,
                        )
                    )
                    append_warning(
                        run,
                        "DELTA_WINDOW_EMPTY",
                        f"{query.source}: no new date window yet",
                    )
                    any_success = True
                    await session.commit()
                    continue
                window_from, window_to = window

            source_quota = quota_by_query[query_key]
            if source_quota <= 0:
                session.add(
                    make_source(
                        query,
                        query_hash,
                        SourceRunStatus.SKIPPED,
                        {"reason": "CANDIDATE_CAP_REACHED", "quota": 0},
                        window_from=window_from,
                        window_to=window_to,
                    )
                )
                append_warning(
                    run,
                    "SOURCE_SKIPPED",
                    f"{query.source} skipped: candidate quota is 0 (cap={cap})",
                )
                await session.commit()
                continue

            run_source = make_source(
                query,
                query_hash,
                SourceRunStatus.RUNNING,
                {},
                window_from=window_from,
                window_to=window_to,
            )
            session.add(run_source)
            await session.flush()
            run_source_id = run_source.id
            await session.commit()

            cursor = None
            page_number = 0
            source_had_success = False
            source_candidates = 0
            source_incomplete = False
            try:
                while True:
                    if candidate_count >= cap or source_candidates >= source_quota:
                        break
                    page_size = min(
                        25,
                        connector.capabilities.max_page_size,
                        source_quota - source_candidates,
                        cap - candidate_count,
                    )
                    started = perf_counter()
                    page = await connector.search(
                        SearchSpec(
                            query=query.query,
                            date_from=window_from,
                            date_to=window_to,
                            cursor=cursor,
                            page_size=page_size,
                        )
                    )
                    duration_ms = int((perf_counter() - started) * 1000)
                    source_had_success = True
                    any_success = True
                    page_number += 1
                    session.add(
                        SourceCallLog(
                            run_id=run.id,
                            source=query.source,
                            endpoint="search",
                            duration_ms=duration_ms,
                        )
                    )
                    for source_paper in page.papers:
                        if (
                            candidate_count >= cap
                            or source_candidates >= source_quota
                        ):
                            break
                        run_source.records_seen += 1
                        try:
                            result = await ingest_source_paper(
                                session, watch_id, source_paper
                            )
                        except IdentityConflict as exc:
                            append_warning(
                                run,
                                "IDENTITY_CONFLICT",
                                f"{source_paper.source}:{source_paper.source_record_id}: {exc}"[
                                    :500
                                ],
                            )
                            continue
                        existing = await session.scalar(
                            select(RunPaper).where(
                                RunPaper.run_id == run.id,
                                RunPaper.paper_id == result.paper.id,
                            )
                        )
                        if existing is not None:
                            continue
                        watch_paper = result.watch_paper
                        already_decided = (
                            is_delta
                            and not result.created_watch_paper
                            and (
                                watch_paper.decision_source
                                == DecisionSource.HUMAN.value
                                or watch_paper.inclusion_status
                                not in RETRYABLE_WATCH_PAPER_STATUSES
                            )
                        )
                        if already_decided:
                            run_source.records_known += 1
                            continue
                        session.add(
                            RunPaper(
                                run_id=run.id,
                                paper_id=result.paper.id,
                                screening_status=ScreeningStatus.PENDING.value,
                            )
                        )
                        run_source.records_new += 1
                        candidate_count += 1
                        source_candidates += 1
                    await session.commit()
                    if (
                        candidate_count >= cap
                        or source_candidates >= source_quota
                    ):
                        break
                    if page.next_cursor is None:
                        break
                    if page_number >= 20:
                        source_incomplete = True
                        append_warning(
                            run,
                            "PAGINATION_LIMIT_REACHED",
                            f"{query.source}: stopped after 20 pages; checkpoint not advanced",
                        )
                        break
                    cursor = page.next_cursor
            except Exception as exc:
                source_error = f"{type(exc).__name__}: {exc}"
                source_status = (
                    SourceRunStatus.PARTIAL
                    if source_had_success
                    else SourceRunStatus.FAILED
                )
                # The failed statement aborted the transaction. Roll back
                # before touching ORM state, then persist the failure through
                # a fresh transaction loaded only by captured ids.
                await session.rollback()
                run = await self._reload_run(session, run_id)
                stored_source = await session.scalar(
                    select(RunSource)
                    .where(RunSource.id == run_source_id)
                    .execution_options(populate_existing=True)
                )
                if run is None or stored_source is None:
                    raise
                stored_source.coverage_gap_json = {
                    "error": source_error[:2000],
                    "retried": False,
                    "quota": source_quota,
                    "records_known": stored_source.records_known,
                }
                stored_source.status = source_status.value
                append_warning(
                    run,
                    "SOURCE_SEARCH_FAILED",
                    (
                        f"{query.source} '{query.query}': {source_error} "
                        "(no source-level retry; checkpoint not advanced)"
                    )[:500],
                )
                await session.commit()
                continue

            if source_incomplete:
                run_source.status = SourceRunStatus.PARTIAL.value
                run_source.coverage_gap_json = {
                    "reason": "PAGINATION_LIMIT_REACHED",
                    "retried": False,
                    "quota": source_quota,
                    "records_known": run_source.records_known,
                }
            else:
                run_source.status = (
                    SourceRunStatus.SUCCEEDED.value
                    if source_had_success
                    else SourceRunStatus.FAILED.value
                )
            if source_had_success and not source_incomplete:
                if run.mode == RunMode.DELTA.value and checkpoint is not None:
                    high_watermark = window_to
                    checkpoint_overlap = max(0, checkpoint.overlap_days)
                else:
                    high_watermark = upper_bound
                    checkpoint_overlap = overlap_days
                await advance_checkpoint(
                    session,
                    watch_id=watch_id,
                    plan_version_id=run.plan_version_id,
                    source=query.source,
                    query_hash=query_hash,
                    high_watermark=high_watermark,
                    overlap_days=checkpoint_overlap,
                )
            await session.commit()

        if candidate_count >= cap:
            append_warning(
                run,
                "CANDIDATE_CAP_REACHED",
                f"stopped at {candidate_count} candidates (cap={cap})",
            )
            await session.commit()
        if is_delta and any_success and candidate_count == 0:
            append_warning(
                run,
                "DELTA_NO_NEW_PAPERS",
                "no new or retryable papers were found in the delta window",
            )
            await session.commit()
        return any_success

    async def _prepare_rescreen(
        self, session: AsyncSession, run: Run, watch: Watch
    ) -> int:
        if run.backfill_kind != "SCREENING":
            raise RunError("UNSUPPORTED_BACKFILL")
        target_ids: list[uuid.UUID] = []
        for raw_id in run.target_paper_ids or []:
            try:
                target_ids.append(uuid.UUID(str(raw_id)))
            except (TypeError, ValueError):
                continue
        if not target_ids:
            return 0
        watch_papers = list(
            await session.scalars(
                select(WatchPaper).where(
                    WatchPaper.watch_id == watch.id,
                    WatchPaper.paper_id.in_(target_ids),
                    WatchPaper.decision_source
                    != DecisionSource.HUMAN.value,
                )
            )
        )
        seen: set[uuid.UUID] = set()
        for watch_paper in watch_papers:
            if watch_paper.paper_id in seen:
                continue
            seen.add(watch_paper.paper_id)
            session.add(
                RunPaper(
                    run_id=run.id,
                    paper_id=watch_paper.paper_id,
                    screening_status=ScreeningStatus.PENDING.value,
                )
            )
        append_warning(
            run,
            "BACKFILL_SCREENING",
            f"{len(seen)} existing auto decisions queued for re-screening",
        )
        await session.commit()
        return len(seen)

    async def _run_backfill(
        self, session: AsyncSession, run: Run, watch: Watch
    ) -> Run:
        run_id = run.id
        run.started_at = utcnow()
        await self._prepare_rescreen(session, run, watch)
        await self._transition(session, run, RunStatus.RETRIEVING)
        await self._finish_stage(
            session, run, "RETRIEVING", StageStatus.SKIPPED
        )
        await self._transition(session, run, RunStatus.NORMALIZING)
        await self._finish_stage(
            session, run, "NORMALIZING", StageStatus.SKIPPED
        )
        return await self._screen_and_finish(session, run, run_id)

    async def _screen_and_finish(
        self, session: AsyncSession, run: Run, run_id: uuid.UUID
    ) -> Run:
        await self._transition(session, run, RunStatus.SCREENING)
        await self._start_stage(session, run, "SCREENING")
        try:
            summary = await run_screening(
                session, run, self.services.gateway, self.services.settings
            )
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            await session.rollback()
            run = await self._reload_run(session, run_id)
            if run is None:
                raise RunError("RUN_NOT_FOUND") from exc
            await self._finish_stage(
                session, run, "SCREENING", StageStatus.FAILED, error
            )
            await self._transition(session, run, RunStatus.FAILED)
            return run

        if summary.processed == 0 and summary.failed > 0:
            await self._finish_stage(
                session,
                run,
                "SCREENING",
                StageStatus.FAILED,
                "all screening batches failed",
            )
            await self._transition(session, run, RunStatus.FAILED)
            return run

        await self._finish_stage(session, run, "SCREENING", StageStatus.SUCCEEDED)
        await session.refresh(run)
        return run

    async def run(self, session: AsyncSession, run_id: uuid.UUID) -> Run:
        run = await session.get(Run, run_id)
        if run is None:
            raise RunError("RUN_NOT_FOUND")
        if run.mode not in {
            RunMode.BASELINE.value,
            RunMode.DELTA.value,
            RunMode.BACKFILL.value,
        }:
            raise RunError("UNSUPPORTED_RUN_MODE")
        if run.status != RunStatus.QUEUED.value:
            raise RunError("RUN_NOT_QUEUED")

        # Re-read the Watch so an archive committed after this Run was queued
        # is observed before any stage starts or connector is called. PAUSED
        # is not a terminal start guard. Do not hold this lock for the run.
        watch = await session.scalar(
            select(Watch)
            .where(Watch.id == run.watch_id)
            .execution_options(populate_existing=True)
        )
        if watch is None:
            raise RunError("WATCH_NOT_FOUND")
        if watch.status == WatchStatus.ARCHIVED.value:
            raise RunError("WATCH_ARCHIVED")

        if run.mode == RunMode.BACKFILL.value:
            return await self._run_backfill(session, run, watch)

        run.started_at = utcnow()
        await self._start_stage(session, run, "RETRIEVING")
        await self._transition(session, run, RunStatus.RETRIEVING)

        any_success = await self._retrieve(session, run, watch)
        await session.refresh(run)
        if not any_success:
            await self._finish_stage(
                session, run, "RETRIEVING", StageStatus.FAILED, "all sources failed"
            )
            await self._transition(session, run, RunStatus.FAILED)
            return run

        await self._finish_stage(session, run, "RETRIEVING", StageStatus.SUCCEEDED)
        await self._transition(session, run, RunStatus.NORMALIZING)
        await self._start_stage(session, run, "NORMALIZING")
        await self._finish_stage(session, run, "NORMALIZING", StageStatus.SUCCEEDED)

        return await self._screen_and_finish(session, run, run_id)
