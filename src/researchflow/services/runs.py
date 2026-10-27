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
    JobStatus,
    PlanStatus,
    RunMode,
    RunStatus,
    SchemaStatus,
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
    Watch,
    utcnow,
)
from researchflow.runtime import Services
from researchflow.services.identity import content_hash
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
ORPHANED_RUN_ERROR = "worker lease expired; run recovered as failed"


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


async def create_baseline_run(
    session: AsyncSession,
    watch: Watch,
    *,
    budget_limit_usd: Decimal | None = None,
    idempotency_key: str | None = None,
    screen_model: str = SCREEN_MODEL,
    screen_prompt_version: str = SCREEN_PROMPT_VERSION,
) -> Run:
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

    raw_budget = (
        budget_limit_usd
        if budget_limit_usd is not None
        else (locked_watch.budget_json or {}).get(
            "baseline_usd", DEFAULT_BASELINE_BUDGET_USD
        )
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

    run = Run(
        watch_id=locked_watch.id,
        mode=RunMode.BASELINE.value,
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
        trigger_type="MANUAL",
    )
    session.add(run)
    await session.flush()
    for stage_name in RUN_STAGE_NAMES:
        session.add(RunStage(run_id=run.id, stage=stage_name))
    session.add(
        Job(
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
        cap = settings.baseline_candidate_cap
        candidate_count = 0
        any_success = False
        cap_reached = False
        seen_queries: set[tuple] = set()

        for query in plan.source_queries:
            if candidate_count >= cap:
                cap_reached = True
                break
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
            if connector is None:
                append_warning(
                    run, "SOURCE_NOT_CONFIGURED", f"{query.source} has no connector"
                )
                continue

            run_source = RunSource(
                run_id=run.id,
                source=query.source,
                query_hash=content_hash(
                    {
                        "query": query.query,
                        "from": plan.time_range.from_,
                        "to": plan.time_range.to,
                    }
                ),
                window_from=plan.time_range.from_,
                window_to=plan.time_range.to,
                status=SourceRunStatus.RUNNING.value,
            )
            session.add(run_source)
            await session.flush()
            run_source_id = run_source.id
            await session.commit()

            cursor = None
            page_number = 0
            source_had_success = False
            try:
                while True:
                    if candidate_count >= cap:
                        cap_reached = True
                        break
                    page_size = min(
                        25,
                        connector.capabilities.max_page_size,
                        cap - candidate_count,
                    )
                    started = perf_counter()
                    page = await connector.search(
                        SearchSpec(
                            query=query.query,
                            date_from=plan.time_range.from_,
                            date_to=plan.time_range.to,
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
                        if candidate_count >= cap:
                            cap_reached = True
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
                        session.add(
                            RunPaper(
                                run_id=run.id,
                                paper_id=result.paper.id,
                                screening_status="PENDING",
                            )
                        )
                        run_source.records_new += 1
                        candidate_count += 1
                    await session.commit()
                    if cap_reached:
                        break
                    if page.next_cursor is None:
                        break
                    if page_number >= 20:
                        append_warning(
                            run,
                            "PAGINATION_LIMIT_REACHED",
                            f"{query.source}: stopped after 20 pages",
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
                stored_source.coverage_gap_json = {"error": source_error[:2000]}
                stored_source.status = source_status.value
                append_warning(
                    run,
                    "SOURCE_SEARCH_FAILED",
                    f"{query.source} '{query.query}': {source_error}"[:500],
                )
                await session.commit()
                continue

            run_source.status = (
                SourceRunStatus.SUCCEEDED.value
                if source_had_success
                else SourceRunStatus.FAILED.value
            )
            await session.commit()

        if cap_reached:
            append_warning(
                run,
                "CANDIDATE_CAP_REACHED",
                f"stopped at {candidate_count} candidates (cap={cap})",
            )
            await session.commit()
        return any_success

    async def run(self, session: AsyncSession, run_id: uuid.UUID) -> Run:
        run = await session.get(Run, run_id)
        if run is None:
            raise RunError("RUN_NOT_FOUND")
        if run.mode != RunMode.BASELINE.value:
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
