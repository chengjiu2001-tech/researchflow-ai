import uuid
from decimal import Decimal
from time import perf_counter

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.config import Settings
from researchflow.connectors.base import AcademicConnector, SearchSpec
from researchflow.enums import (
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

RUN_STAGE_NAMES = (
    "RETRIEVING",
    "NORMALIZING",
    "SCREENING",
    "EXTRACTING",
    "VERIFYING",
    "PUBLISHING",
)


class RunError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def create_baseline_run(
    session: AsyncSession,
    watch: Watch,
    *,
    budget_limit_usd: Decimal | None = None,
    idempotency_key: str | None = None,
    screen_model: str = SCREEN_MODEL,
    screen_prompt_version: str = SCREEN_PROMPT_VERSION,
) -> Run:
    if budget_limit_usd is not None and budget_limit_usd < 0:
        raise RunError("INVALID_BUDGET")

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
        budget_limit_usd=(
            budget_limit_usd if budget_limit_usd is not None else Decimal("10.00")
        ),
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
    assert_run_transition(run.status, RunStatus.FAILED.value)
    run.status = RunStatus.FAILED.value
    run.finished_at = utcnow()
    append_warning(run, "RUN_FAILED", error[:500])
    await session.commit()
    return run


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
            await session.commit()

            cursor = None
            page_number = 0
            source_had_success = False
            source_error: str | None = None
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
                                session, watch.id, source_paper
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
                run_source.coverage_gap_json = {"error": source_error[:2000]}
                append_warning(
                    run,
                    "SOURCE_SEARCH_FAILED",
                    f"{query.source} '{query.query}': {source_error}"[:500],
                )
            finally:
                run_source.status = (
                    SourceRunStatus.SUCCEEDED.value
                    if source_had_success and source_error is None
                    else SourceRunStatus.PARTIAL.value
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
