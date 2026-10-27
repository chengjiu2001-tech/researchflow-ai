import re
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select

from researchflow.config import Settings
from researchflow.connectors.base import ConnectorCapabilities, SearchPage, SourcePaper
from researchflow.db import get_session
from researchflow.enums import (
    JobStatus,
    PlanStatus,
    RunStatus,
    SchemaStatus,
    SourceRunStatus,
    StageStatus,
    WatchStatus,
)
from researchflow.jobs import run_available_once
from researchflow.llm.gateway import LLMResult, LLMUsage, LLMValidationError
from researchflow.llm.screen_agent import ScreeningBatchResult, ScreeningDecisionItem
from researchflow.main import create_app
from researchflow.models import (
    DatasetVersion,
    Job,
    ModelCall,
    PlanVersion,
    Run,
    RunPaper,
    RunSource,
    RunStage,
    SchemaVersion,
    ScreeningDecision,
    Watch,
    WatchPaper,
    utcnow,
)
from researchflow.runtime import Services
from researchflow.services.compiler import FieldSpec, PlanDraft, PlanTimeRange, SourceQuery
from researchflow.services.ingest import ingest_source_paper
from researchflow.services.runs import (
    BaselineRunner,
    RunError,
    create_baseline_run,
    mark_run_failed,
)
from researchflow.services.worker_handlers import build_handlers

RECORD_ID_PATTERN = re.compile(r'"record_id": "([0-9a-f-]{36})"')
SCREENING_COST = Decimal("0.000100")


class SessionOverride:
    def __init__(self, session):
        self.session = session

    async def __call__(self):
        yield self.session


def memory_paper(
    source_record_id: str = "W1",
    *,
    title: str = "Memory for agents",
    doi: str = "10.1000/one",
    url: str = "https://example.org/1",
) -> SourcePaper:
    return SourcePaper(
        source="openalex",
        source_record_id=source_record_id,
        title=title,
        abstract="We test a memory module for agents.",
        publication_date=date(2025, 1, 1),
        authors=["Ada"],
        doi=doi,
        arxiv_id=None,
        url=url,
        license="cc-by",
        oa_status="gold",
        venue=None,
        source_updated_at=datetime(2025, 1, 1, tzinfo=UTC),
        raw={"id": source_record_id},
    )


class FakeConnector:
    name = "openalex"
    capabilities = ConnectorCapabilities(True, True, 25)

    def __init__(self):
        self.calls = 0

    async def search(self, spec):
        self.calls += 1
        return SearchPage(papers=[memory_paper()], next_cursor=None)


class TwoPaperConnector(FakeConnector):
    async def search(self, spec):
        self.calls += 1
        return SearchPage(
            papers=[
                memory_paper(),
                memory_paper(
                    "W2",
                    title="Agent memory revisited",
                    doi="10.1000/two",
                    url="https://example.org/2",
                ),
            ],
            next_cursor=None,
        )


class FailingConnector(FakeConnector):
    async def search(self, spec):
        self.calls += 1
        raise RuntimeError("all sources unavailable")


def llm_result(content, *, cost: Decimal = SCREENING_COST, model: str = "deepseek-flash"):
    return LLMResult(
        content=content,
        model=model,
        provider_model="fake",
        usage=LLMUsage(10, 0, 5),
        cost_usd=cost,
        request_id="fake-request",
        input_hash="h" * 64,
    )


def include_decisions(record_ids: list[str]) -> list[ScreeningDecisionItem]:
    return [
        ScreeningDecisionItem(
            record_id=record_id,
            decision="INCLUDE",
            criteria_hit=["must study memory"],
            rationale="memory module",
            confidence_band="HIGH",
        )
        for record_id in record_ids
    ]


class FakeScreenGateway:
    def __init__(self) -> None:
        self.calls = 0

    async def complete_json(self, **kwargs):
        self.calls += 1
        record_ids = RECORD_ID_PATTERN.findall(kwargs["user"])
        return llm_result(
            ScreeningBatchResult(decisions=include_decisions(record_ids)),
            model=kwargs["model"],
        )


class MissingDecisionGateway(FakeScreenGateway):
    async def complete_json(self, **kwargs):
        self.calls += 1
        return llm_result(
            ScreeningBatchResult(decisions=[]), model=kwargs["model"]
        )


class DuplicateDecisionGateway(FakeScreenGateway):
    async def complete_json(self, **kwargs):
        self.calls += 1
        record_ids = RECORD_ID_PATTERN.findall(kwargs["user"])
        duplicated = [record_id for record_id in record_ids for _ in range(2)]
        return llm_result(
            ScreeningBatchResult(decisions=include_decisions(duplicated)),
            model=kwargs["model"],
        )


class SchemaValidationFailureGateway(FakeScreenGateway):
    async def complete_json(self, **kwargs):
        self.calls += 1
        raise LLMValidationError(
            "response failed schema validation",
            llm_result(ScreeningBatchResult(decisions=[]), model=kwargs["model"]),
        )


class PreflightFailGateway(FakeScreenGateway):
    """Deletes the WatchPaper in another session after the paid gateway call."""

    def __init__(self, session_factory, watch_id):
        super().__init__()
        self.session_factory = session_factory
        self.watch_id = watch_id

    async def complete_json(self, **kwargs):
        record_ids = RECORD_ID_PATTERN.findall(kwargs["user"])
        async with self.session_factory() as session:
            await session.execute(
                delete(WatchPaper).where(WatchPaper.watch_id == self.watch_id)
            )
            await session.commit()
        self.calls += 1
        return llm_result(
            ScreeningBatchResult(decisions=include_decisions(record_ids)),
            model=kwargs["model"],
        )


class ArchiveWatchGateway(FakeScreenGateway):
    """Archives the Watch in another committed session during screening."""

    def __init__(self, session_factory, watch_id):
        super().__init__()
        self.session_factory = session_factory
        self.watch_id = watch_id

    async def complete_json(self, **kwargs):
        async with self.session_factory() as session:
            stored_watch = await session.get(Watch, self.watch_id)
            assert stored_watch is not None
            stored_watch.status = WatchStatus.ARCHIVED.value
            await session.commit()
        return await super().complete_json(**kwargs)


def plan() -> PlanDraft:
    return PlanDraft(
        topic="Agent memory",
        summary="memory",
        concepts=["agent memory"],
        sources=["openalex"],
        time_range=PlanTimeRange(from_=date(2024, 1, 1), to=None),
        source_queries=[SourceQuery(source="openalex", query="agent memory")],
        inclusion_rules=["must study memory"],
        exclusion_rules=["not a research paper"],
        field_schema=[FieldSpec(key="memory_type", label="Memory type", type="string")],
        estimated_yield={"candidates_per_month": 1},
    )


def settings(**overrides) -> Settings:
    values = {
        "_env_file": None,
        "deepseek_api_key": "test",
        "screening_batch_size": 10,
    }
    values.update(overrides)
    return Settings(**values)


def make_services(gateway, connector, **settings_overrides) -> Services:
    return Services(
        settings=settings(**settings_overrides),
        gateway=gateway,
        connectors={"openalex": connector},
    )


def make_app(services: Services, session):
    app = create_app(services=services)
    app.dependency_overrides[get_session] = SessionOverride(session)
    return app


async def make_active_watch(session) -> Watch:
    watch = Watch(
        name="Agent memory",
        question="How do agents remember?",
        description="",
        sources=["openalex"],
        time_range={},
        schedule_json={},
        budget_json={},
        status=WatchStatus.ACTIVE.value,
    )
    session.add(watch)
    await session.flush()
    plan_row = PlanVersion(
        watch_id=watch.id,
        version=1,
        status="ACTIVE",
        plan_json=plan().model_dump(mode="json"),
        validation_json={"valid": True, "errors": [], "warnings": []},
        pilot_json={"success": True},
        approved_at=utcnow(),
    )
    session.add(plan_row)
    await session.flush()
    schema = SchemaVersion(
        watch_id=watch.id,
        version=1,
        fields_json=[plan().field_schema[0].model_dump(mode="json")],
        status="ACTIVE",
        activated_at=utcnow(),
    )
    session.add(schema)
    await session.flush()
    watch.active_plan_version_id = plan_row.id
    watch.active_schema_version_id = schema.id
    await session.commit()
    return watch


async def count(session, model) -> int:
    return await session.scalar(select(func.count()).select_from(model))


@pytest.mark.asyncio
async def test_baseline_run_retrieves_and_screens(db_session):
    watch = await make_active_watch(db_session)
    connector = FakeConnector()
    gateway = FakeScreenGateway()
    services = make_services(gateway, connector)
    run = await create_baseline_run(
        db_session, watch, budget_limit_usd=Decimal("1.00")
    )
    assert run.status == RunStatus.QUEUED.value
    assert run.budget_limit_usd == Decimal("1.00")

    finished = await BaselineRunner(services).run(db_session, run.id)
    await db_session.refresh(finished)
    assert finished.status == RunStatus.SCREENING.value
    assert finished.actual_cost_usd == SCREENING_COST

    assert connector.calls == 1
    assert gateway.calls == 1

    run_papers = (
        await db_session.scalars(select(RunPaper).where(RunPaper.run_id == run.id))
    ).all()
    assert len(run_papers) == 1
    assert run_papers[0].screening_status == "INCLUDED"

    watch_paper = await db_session.scalar(
        select(WatchPaper).where(WatchPaper.watch_id == watch.id)
    )
    assert watch_paper is not None
    assert watch_paper.inclusion_status == "INCLUDED"
    assert watch_paper.decision_source == "AUTO"
    assert watch_paper.last_evaluated_plan_version_id == run.plan_version_id

    decision = await db_session.scalar(
        select(ScreeningDecision).where(ScreeningDecision.run_id == run.id)
    )
    assert decision is not None
    assert decision.decision == "INCLUDE"
    assert decision.watch_paper_id == watch_paper.id
    assert decision.model_call_id is not None

    model_call = await db_session.get(ModelCall, decision.model_call_id)
    assert model_call is not None
    assert model_call.stage == "SCREENING"
    assert model_call.agent == "screen"
    assert model_call.prompt_version == "screen.v1"
    assert model_call.cost_usd == SCREENING_COST

    stage = await db_session.scalar(
        select(RunStage).where(
            RunStage.run_id == run.id, RunStage.stage == "SCREENING"
        )
    )
    assert stage is not None
    assert stage.status == StageStatus.SUCCEEDED.value
    assert stage.attempts == 1

    stages = (
        await db_session.scalars(
            select(RunStage).where(RunStage.run_id == run.id)
        )
    ).all()
    assert len(stages) == 6

    assert any(item["code"] == "SCREENING_COMPLETE" for item in finished.warnings_json)


@pytest.mark.asyncio
async def test_baseline_run_preserves_a_human_screening_decision(db_session):
    watch = await make_active_watch(db_session)
    seeded = await ingest_source_paper(db_session, watch.id, memory_paper())
    human = await db_session.scalar(
        select(WatchPaper).where(
            WatchPaper.watch_id == watch.id,
            WatchPaper.paper_id == seeded.paper.id,
        )
    )
    assert human is not None
    human.inclusion_status = "EXCLUDED"
    human.decision_source = "HUMAN"
    human.last_evaluated_plan_version_id = None
    await db_session.commit()

    services = make_services(FakeScreenGateway(), FakeConnector())
    run = await create_baseline_run(db_session, watch, budget_limit_usd=Decimal("1"))
    finished = await BaselineRunner(services).run(db_session, run.id)
    await db_session.refresh(finished)

    assert finished.status == RunStatus.SCREENING.value
    assert finished.actual_cost_usd == SCREENING_COST

    await db_session.refresh(human)
    assert human.inclusion_status == "EXCLUDED"
    assert human.decision_source == "HUMAN"
    assert human.last_evaluated_plan_version_id is None

    run_paper = await db_session.scalar(
        select(RunPaper).where(RunPaper.run_id == run.id)
    )
    assert run_paper is not None
    assert run_paper.screening_status == "INCLUDED"

    decisions = (
        await db_session.scalars(
            select(ScreeningDecision).where(ScreeningDecision.run_id == run.id)
        )
    ).all()
    assert len(decisions) == 1
    assert decisions[0].decision_source == "AUTO"
    assert decisions[0].decision == "INCLUDE"

    model_calls = (
        await db_session.scalars(select(ModelCall).where(ModelCall.run_id == run.id))
    ).all()
    assert len(model_calls) == 1
    assert model_calls[0].cost_usd == SCREENING_COST


@pytest.mark.asyncio
async def test_baseline_run_fails_when_every_source_search_fails(db_session):
    watch = await make_active_watch(db_session)
    connector = FailingConnector()
    gateway = FakeScreenGateway()
    services = make_services(gateway, connector)
    run = await create_baseline_run(db_session, watch, budget_limit_usd=Decimal("1"))

    finished = await BaselineRunner(services).run(db_session, run.id)
    await db_session.refresh(finished)

    assert finished.status == RunStatus.FAILED.value
    assert finished.actual_cost_usd == Decimal("0")
    assert connector.calls == 1
    assert gateway.calls == 0
    assert any(
        item["code"] == "SOURCE_SEARCH_FAILED" for item in finished.warnings_json
    )
    assert not any(
        item["code"] == "SCREENING_COMPLETE" for item in finished.warnings_json
    )

    run_sources = (
        await db_session.scalars(select(RunSource).where(RunSource.run_id == run.id))
    ).all()
    assert len(run_sources) == 1
    assert run_sources[0].status == SourceRunStatus.FAILED.value
    assert run_sources[0].records_seen == 0
    assert run_sources[0].records_new == 0
    assert run_sources[0].coverage_gap_json["error"].startswith("RuntimeError:")

    assert await count(db_session, RunPaper) == 0
    assert await count(db_session, ScreeningDecision) == 0
    assert await count(db_session, ModelCall) == 0

    retrieving = await db_session.scalar(
        select(RunStage).where(
            RunStage.run_id == run.id, RunStage.stage == "RETRIEVING"
        )
    )
    assert retrieving is not None
    assert retrieving.status == StageStatus.FAILED.value
    assert retrieving.attempts == 1


@pytest.mark.asyncio
async def test_baseline_run_stops_when_budget_is_already_exhausted(db_session):
    watch = await make_active_watch(db_session)
    connector = FakeConnector()
    gateway = FakeScreenGateway()
    services = make_services(gateway, connector)
    run = await create_baseline_run(db_session, watch, budget_limit_usd=Decimal("0"))

    finished = await BaselineRunner(services).run(db_session, run.id)
    await db_session.refresh(finished)
    assert finished.actual_cost_usd == Decimal("0")
    assert any(item["code"] == "BUDGET_LIMITED" for item in finished.warnings_json)
    assert not any(
        item["code"] == "BUDGET_EXHAUSTED" for item in finished.warnings_json
    )
    assert connector.calls == 1
    assert gateway.calls == 0

    run_paper = await db_session.scalar(
        select(RunPaper).where(RunPaper.run_id == run.id)
    )
    assert run_paper is not None
    assert run_paper.screening_status == "PENDING"
    assert run_paper.attempts == 0
    assert await count(
        db_session,
        ScreeningDecision,
    ) == 0


@pytest.mark.asyncio
async def test_mark_run_failed_terminates_a_queued_run(db_session):
    watch = await make_active_watch(db_session)
    run = await create_baseline_run(db_session, watch)
    failed = await mark_run_failed(db_session, run.id, "unexpected failure")
    assert failed is not None
    await db_session.refresh(failed)
    assert failed.status == RunStatus.FAILED.value
    assert failed.finished_at is not None
    assert any(item["code"] == "RUN_FAILED" for item in failed.warnings_json)


@pytest.mark.asyncio
async def test_create_baseline_run_rejects_stale_archived_watch(
    db_session, db_factory
):
    watch = await make_active_watch(db_session)
    watch_id = watch.id

    async with db_factory() as other:
        stored_watch = await other.get(Watch, watch_id)
        assert stored_watch is not None
        stored_watch.status = WatchStatus.ARCHIVED.value
        await other.commit()

    with pytest.raises(RunError) as exc:
        await create_baseline_run(db_session, watch, budget_limit_usd=Decimal("1"))
    assert exc.value.code == "WATCH_ARCHIVED"

    async with db_factory() as session:
        stored_watch = await session.get(Watch, watch_id)
        assert stored_watch is not None
        assert stored_watch.status == WatchStatus.ARCHIVED.value
        assert await count(session, Run) == 0
        assert await count(session, Job) == 0
        assert await count(session, RunStage) == 0


@pytest.mark.asyncio
async def test_create_baseline_run_replays_idempotently_after_watch_is_archived(
    db_session, db_factory
):
    watch = await make_active_watch(db_session)
    watch_id = watch.id
    first = await create_baseline_run(
        db_session, watch, budget_limit_usd=Decimal("1"), idempotency_key="replay-key"
    )

    async with db_factory() as other:
        stored_watch = await other.get(Watch, watch_id)
        assert stored_watch is not None
        stored_watch.status = WatchStatus.ARCHIVED.value
        await other.commit()

    replay = await create_baseline_run(
        db_session, watch, budget_limit_usd=Decimal("1"), idempotency_key="replay-key"
    )

    assert replay.id == first.id
    assert await count(db_session, Run) == 1
    assert await count(db_session, Job) == 1
    assert await count(db_session, RunStage) == 6
    assert await count(db_session, RunPaper) == 0


@pytest.mark.parametrize(
    ("target", "expected_code"),
    [("plan", "PLAN_NOT_APPROVED"), ("schema", "SCHEMA_NOT_ACTIVE")],
)
@pytest.mark.asyncio
async def test_create_baseline_run_ignores_stale_active_status_in_identity_map(
    db_session, db_factory, target, expected_code
):
    watch = await make_active_watch(db_session)
    if target == "plan":
        model = PlanVersion
        row_id = watch.active_plan_version_id
        new_status = PlanStatus.SUPERSEDED.value
    else:
        model = SchemaVersion
        row_id = watch.active_schema_version_id
        new_status = SchemaStatus.SUPERSEDED.value
    assert row_id is not None
    stale_identity_map_row = await db_session.get(model, row_id)
    assert stale_identity_map_row is not None
    assert stale_identity_map_row.status == "ACTIVE"

    async with db_factory() as other:
        stale_row = await other.get(model, row_id)
        assert stale_row is not None
        stale_row.status = new_status
        await other.commit()

    with pytest.raises(RunError) as exc:
        await create_baseline_run(db_session, watch, budget_limit_usd=Decimal("1"))
    assert exc.value.code == expected_code

    async with db_factory() as session:
        assert await count(session, Run) == 0
        assert await count(session, Job) == 0
        assert await count(session, RunStage) == 0


@pytest.mark.asyncio
async def test_create_baseline_run_rejects_paused_watch(db_session, db_factory):
    watch = await make_active_watch(db_session)
    watch_id = watch.id
    watch.status = WatchStatus.PAUSED.value
    await db_session.commit()

    with pytest.raises(RunError) as exc:
        await create_baseline_run(db_session, watch)
    assert exc.value.code == "WATCH_NOT_ACTIVE"

    async with db_factory() as session:
        assert await count(session, Run) == 0
        assert await count(session, Job) == 0
        stored_watch = await session.get(Watch, watch_id)
        assert stored_watch is not None
        assert stored_watch.status == WatchStatus.PAUSED.value


@pytest.mark.asyncio
async def test_execute_baseline_fails_archived_watch_without_source_calls(
    db_session, db_factory
):
    watch = await make_active_watch(db_session)
    watch_id = watch.id
    run = await create_baseline_run(db_session, watch, budget_limit_usd=Decimal("1"))
    run_id = run.id

    async with db_factory() as other:
        stored_watch = await other.get(Watch, watch_id)
        assert stored_watch is not None
        stored_watch.status = WatchStatus.ARCHIVED.value
        await other.commit()

    connector = FakeConnector()
    gateway = FakeScreenGateway()
    handlers = build_handlers(make_services(gateway, connector))
    assert await run_available_once(db_factory, handlers, worker_id="test") is True

    assert connector.calls == 0
    assert gateway.calls == 0

    async with db_factory() as session:
        stored_run = await session.get(Run, run_id)
        assert stored_run is not None
        assert stored_run.status == RunStatus.FAILED.value
        assert stored_run.actual_cost_usd == Decimal("0")
        assert any(item["code"] == "RUN_FAILED" for item in stored_run.warnings_json)
        assert await count(
            session,
            RunSource,
        ) == 0
        assert await count(
            session,
            RunPaper,
        ) == 0
        retrieving = await session.scalar(
            select(RunStage).where(
                RunStage.run_id == run_id, RunStage.stage == "RETRIEVING"
            )
        )
        assert retrieving is not None
        assert retrieving.status == StageStatus.PENDING.value
        assert retrieving.started_at is None
        job = await session.scalar(
            select(Job).where(Job.payload["run_id"].astext == str(run_id))
        )
        assert job is not None
        assert job.status == JobStatus.FAILED.value


@pytest.mark.asyncio
async def test_paused_watch_does_not_block_a_queued_run(db_session):
    watch = await make_active_watch(db_session)
    connector = FakeConnector()
    gateway = FakeScreenGateway()
    run = await create_baseline_run(db_session, watch, budget_limit_usd=Decimal("1"))
    watch.status = WatchStatus.PAUSED.value
    await db_session.commit()

    finished = await BaselineRunner(make_services(gateway, connector)).run(
        db_session, run.id
    )
    await db_session.refresh(finished)
    assert finished.status == RunStatus.SCREENING.value
    assert connector.calls == 1
    assert gateway.calls == 1


@pytest.mark.parametrize("gateway_class", [MissingDecisionGateway, DuplicateDecisionGateway])
@pytest.mark.asyncio
async def test_invalid_screening_batch_persists_paid_cost_and_marks_failed(
    db_session, gateway_class
):
    watch = await make_active_watch(db_session)
    gateway = gateway_class()
    services = make_services(gateway, FakeConnector())
    run = await create_baseline_run(db_session, watch, budget_limit_usd=Decimal("1"))

    finished = await BaselineRunner(services).run(db_session, run.id)
    await db_session.refresh(finished)

    assert gateway.calls == 1
    assert finished.status == RunStatus.FAILED.value
    assert finished.actual_cost_usd == SCREENING_COST

    model_calls = (
        await db_session.scalars(select(ModelCall).where(ModelCall.run_id == run.id))
    ).all()
    assert len(model_calls) == 1
    assert model_calls[0].stage == "SCREENING"
    assert model_calls[0].agent == "screen"
    assert model_calls[0].prompt_version == "screen.v1"
    assert model_calls[0].cost_usd == SCREENING_COST

    run_paper = await db_session.scalar(
        select(RunPaper).where(RunPaper.run_id == run.id)
    )
    assert run_paper is not None
    assert run_paper.screening_status == "FAILED"
    assert run_paper.attempts == 1
    assert run_paper.error_class == "ScreeningValidationError"
    assert run_paper.error_detail

    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(ScreeningDecision)
            .where(ScreeningDecision.run_id == run.id)
        )
        == 0
    )
    watch_paper = await db_session.scalar(
        select(WatchPaper).where(WatchPaper.watch_id == watch.id)
    )
    assert watch_paper is not None
    assert watch_paper.inclusion_status == "PENDING"
    assert any(
        item["code"] == "SCREENING_BATCH_FAILED" for item in finished.warnings_json
    )
    stage = await db_session.scalar(
        select(RunStage).where(
            RunStage.run_id == run.id, RunStage.stage == "SCREENING"
        )
    )
    assert stage is not None
    assert stage.status == StageStatus.FAILED.value


@pytest.mark.asyncio
async def test_gateway_schema_validation_failure_persists_paid_cost_and_fails_run(
    db_session,
):
    watch = await make_active_watch(db_session)
    gateway = SchemaValidationFailureGateway()
    services = make_services(gateway, FakeConnector())
    run = await create_baseline_run(db_session, watch, budget_limit_usd=Decimal("1"))

    finished = await BaselineRunner(services).run(db_session, run.id)
    await db_session.refresh(finished)

    assert gateway.calls == 1
    assert finished.status == RunStatus.FAILED.value
    assert finished.actual_cost_usd == SCREENING_COST

    model_calls = (
        await db_session.scalars(select(ModelCall).where(ModelCall.run_id == run.id))
    ).all()
    assert len(model_calls) == 1
    assert model_calls[0].cost_usd == SCREENING_COST

    run_paper = await db_session.scalar(
        select(RunPaper).where(RunPaper.run_id == run.id)
    )
    assert run_paper is not None
    assert run_paper.screening_status == "FAILED"
    assert run_paper.attempts == 1
    assert run_paper.error_class == "ScreeningValidationError"

    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(ScreeningDecision)
            .where(ScreeningDecision.run_id == run.id)
        )
        == 0
    )
    stage = await db_session.scalar(
        select(RunStage).where(
            RunStage.run_id == run.id, RunStage.stage == "SCREENING"
        )
    )
    assert stage is not None
    assert stage.status == StageStatus.FAILED.value


@pytest.mark.asyncio
async def test_mapping_failure_rolls_back_partial_batch_and_keeps_paid_cost(
    db_session, monkeypatch
):
    from researchflow.services import screening as screening_module

    watch = await make_active_watch(db_session)
    services = make_services(FakeScreenGateway(), FakeConnector())
    run = await create_baseline_run(db_session, watch, budget_limit_usd=Decimal("1"))
    run_id = run.id
    watch_id = watch.id

    def explode(**kwargs):
        raise RuntimeError("decision mapping exploded")

    monkeypatch.setattr(screening_module, "ScreeningDecision", explode)

    finished = await BaselineRunner(services).run(db_session, run_id)
    await db_session.refresh(finished)

    assert finished.status == RunStatus.FAILED.value
    assert finished.actual_cost_usd == SCREENING_COST

    model_calls = (
        await db_session.scalars(select(ModelCall).where(ModelCall.run_id == run_id))
    ).all()
    assert len(model_calls) == 1
    assert model_calls[0].cost_usd == SCREENING_COST

    run_paper = await db_session.scalar(
        select(RunPaper).where(RunPaper.run_id == run_id)
    )
    assert run_paper is not None
    assert run_paper.screening_status == "PENDING"
    assert run_paper.attempts == 0

    watch_paper = await db_session.scalar(
        select(WatchPaper).where(WatchPaper.watch_id == watch_id)
    )
    assert watch_paper is not None
    assert watch_paper.inclusion_status == "PENDING"

    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(ScreeningDecision)
            .where(ScreeningDecision.run_id == run_id)
        )
        == 0
    )
    stage = await db_session.scalar(
        select(RunStage).where(
            RunStage.run_id == run_id, RunStage.stage == "SCREENING"
        )
    )
    assert stage is not None
    assert stage.status == StageStatus.FAILED.value


@pytest.mark.asyncio
async def test_multi_row_mapping_failure_rolls_back_all_rows_and_keeps_paid_cost(
    db_session, monkeypatch
):
    from researchflow.services import screening as screening_module

    watch = await make_active_watch(db_session)
    gateway = FakeScreenGateway()
    services = make_services(
        gateway, TwoPaperConnector(), screening_batch_size=2
    )
    run = await create_baseline_run(db_session, watch, budget_limit_usd=Decimal("1"))
    run_id = run.id
    watch_id = watch.id

    original_decision = screening_module.ScreeningDecision
    decision_calls = 0

    def fail_on_second_decision(*args, **kwargs):
        nonlocal decision_calls
        decision_calls += 1
        if decision_calls == 2:
            raise RuntimeError("second decision mapping exploded")
        return original_decision(*args, **kwargs)

    monkeypatch.setattr(
        screening_module, "ScreeningDecision", fail_on_second_decision
    )

    finished = await BaselineRunner(services).run(db_session, run_id)
    await db_session.refresh(finished)

    assert gateway.calls == 1
    assert decision_calls == 2
    assert finished.status == RunStatus.FAILED.value
    assert finished.actual_cost_usd == SCREENING_COST

    model_calls = (
        await db_session.scalars(select(ModelCall).where(ModelCall.run_id == run_id))
    ).all()
    assert len(model_calls) == 1
    assert model_calls[0].cost_usd == SCREENING_COST

    run_papers = (
        await db_session.scalars(select(RunPaper).where(RunPaper.run_id == run_id))
    ).all()
    assert len(run_papers) == 2
    assert {run_paper.screening_status for run_paper in run_papers} == {"PENDING"}
    assert {run_paper.attempts for run_paper in run_papers} == {0}

    watch_papers = (
        await db_session.scalars(
            select(WatchPaper).where(WatchPaper.watch_id == watch_id)
        )
    ).all()
    assert len(watch_papers) == 2
    assert {watch_paper.inclusion_status for watch_paper in watch_papers} == {
        "PENDING"
    }

    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(ScreeningDecision)
            .where(ScreeningDecision.run_id == run_id)
        )
        == 0
    )
    stage = await db_session.scalar(
        select(RunStage).where(
            RunStage.run_id == run_id, RunStage.stage == "SCREENING"
        )
    )
    assert stage is not None
    assert stage.status == StageStatus.FAILED.value


@pytest.mark.asyncio
async def test_preflight_failure_keeps_paid_cost_and_leaves_batch_untouched(
    db_session, db_factory
):
    watch = await make_active_watch(db_session)
    watch_id = watch.id
    gateway = PreflightFailGateway(db_factory, watch_id)
    services = make_services(gateway, FakeConnector())
    run = await create_baseline_run(db_session, watch, budget_limit_usd=Decimal("1"))

    finished = await BaselineRunner(services).run(db_session, run.id)
    await db_session.refresh(finished)

    assert gateway.calls == 1
    assert finished.status == RunStatus.FAILED.value
    assert finished.actual_cost_usd == SCREENING_COST

    model_calls = (
        await db_session.scalars(select(ModelCall).where(ModelCall.run_id == run.id))
    ).all()
    assert len(model_calls) == 1
    assert model_calls[0].cost_usd == SCREENING_COST

    run_paper = await db_session.scalar(
        select(RunPaper).where(RunPaper.run_id == run.id)
    )
    assert run_paper is not None
    assert run_paper.screening_status == "PENDING"
    assert run_paper.attempts == 0
    assert run_paper.error_class is None
    assert run_paper.error_detail is None

    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(ScreeningDecision)
            .where(ScreeningDecision.run_id == run.id)
        )
        == 0
    )
    assert await count(db_session, WatchPaper) == 0
    stage = await db_session.scalar(
        select(RunStage).where(
            RunStage.run_id == run.id, RunStage.stage == "SCREENING"
        )
    )
    assert stage is not None
    assert stage.status == StageStatus.FAILED.value


@pytest.mark.asyncio
async def test_run_api_creates_one_job_and_replays_idempotently(db_session):
    watch = await make_active_watch(db_session)
    watch_id = watch.id
    services = make_services(
        FakeScreenGateway(),
        FakeConnector(),
        deepseek_flash_model="deepseek-configured-screen",
    )
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        first = await client.post(
            f"/api/v1/watches/{watch_id}/runs",
            json={"budget_limit_usd": 1, "idempotency_key": "key-1"},
        )
        assert first.status_code == 202, first.text
        body = first.json()
        run_id = body["id"]
        assert body["status"] == RunStatus.QUEUED.value
        assert body["mode"] == "BASELINE"
        assert body["watch_id"] == str(watch_id)
        assert body["budget_limit_usd"] == 1.0
        assert body["actual_cost_usd"] == 0.0

        stored_run = await db_session.get(Run, uuid.UUID(run_id))
        assert stored_run is not None
        assert stored_run.snapshot_json["models"] == {
            "screen": "deepseek-configured-screen"
        }
        assert stored_run.snapshot_json["prompts"] == {"screen": "screen.v1"}

        jobs = (await db_session.scalars(select(Job))).all()
        assert len(jobs) == 1
        assert jobs[0].kind == "execute_baseline"
        assert jobs[0].status == JobStatus.PENDING.value
        assert jobs[0].payload == {"run_id": run_id}
        assert jobs[0].max_attempts == 1

        replay = await client.post(
            f"/api/v1/watches/{watch_id}/runs",
            json={"budget_limit_usd": 1, "idempotency_key": "key-1"},
        )
        assert replay.status_code == 202, replay.text
        assert replay.json()["id"] == run_id
        assert await count(db_session, Run) == 1
        assert await count(db_session, Job) == 1

        listing = await client.get(f"/api/v1/watches/{watch_id}/runs")
        assert listing.status_code == 200
        assert [item["id"] for item in listing.json()] == [run_id]

        detail = await client.get(f"/api/v1/runs/{run_id}")
        assert detail.status_code == 200
        assert detail.json()["id"] == run_id
        assert detail.json()["status"] == RunStatus.QUEUED.value


@pytest.mark.asyncio
async def test_run_api_rejects_missing_and_inactive_watches(db_session):
    paused = await make_active_watch(db_session)
    paused_id = paused.id
    paused.status = WatchStatus.PAUSED.value
    await db_session.commit()

    archived = await make_active_watch(db_session)
    archived_id = archived.id
    archived.status = WatchStatus.ARCHIVED.value
    await db_session.commit()

    services = make_services(FakeScreenGateway(), FakeConnector())
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        missing = await client.post(f"/api/v1/watches/{uuid.uuid4()}/runs", json={})
        inactive = await client.post(f"/api/v1/watches/{paused_id}/runs", json={})
        archived_response = await client.post(
            f"/api/v1/watches/{archived_id}/runs", json={}
        )

    assert missing.status_code == 404
    assert missing.json()["code"] == "WATCH_NOT_FOUND"
    assert inactive.status_code == 409
    assert inactive.json()["code"] == "WATCH_NOT_ACTIVE"
    assert archived_response.status_code == 409
    assert archived_response.json()["code"] == "WATCH_ARCHIVED"
    assert await count(db_session, Run) == 0
    assert await count(db_session, Job) == 0


@pytest.mark.asyncio
async def test_run_api_rejects_a_second_active_run(db_session):
    watch = await make_active_watch(db_session)
    watch_id = watch.id
    services = make_services(FakeScreenGateway(), FakeConnector())
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        first = await client.post(f"/api/v1/watches/{watch_id}/runs", json={})
        assert first.status_code == 202, first.text
        run_id = first.json()["id"]

        second = await client.post(
            f"/api/v1/watches/{watch_id}/runs",
            json={"idempotency_key": "another-key"},
        )

    assert second.status_code == 409
    assert second.json()["code"] == "RUN_IN_PROGRESS"
    assert await count(db_session, Run) == 1
    assert await count(db_session, Job) == 1
    stored_run = await db_session.get(Run, uuid.UUID(run_id))
    assert stored_run is not None
    assert stored_run.status == RunStatus.QUEUED.value


@pytest.mark.asyncio
async def test_list_runs_for_missing_watch_returns_404(db_session):
    services = make_services(FakeScreenGateway(), FakeConnector())
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(f"/api/v1/watches/{uuid.uuid4()}/runs")

    assert response.status_code == 404
    assert response.json()["code"] == "WATCH_NOT_FOUND"


@pytest.mark.asyncio
async def test_get_missing_run_returns_404(db_session):
    services = make_services(FakeScreenGateway(), FakeConnector())
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(f"/api/v1/runs/{uuid.uuid4()}")

    assert response.status_code == 404
    assert response.json()["code"] == "RUN_NOT_FOUND"


@pytest.mark.asyncio
async def test_execute_baseline_auto_publishes_candidate_dataset(
    db_session, db_factory
):
    watch = await make_active_watch(db_session)
    watch_id = watch.id
    run = await create_baseline_run(db_session, watch, budget_limit_usd=Decimal("1"))
    run_id = run.id

    connector = FakeConnector()
    gateway = FakeScreenGateway()
    handlers = build_handlers(make_services(gateway, connector))
    assert await run_available_once(db_factory, handlers, worker_id="test") is True
    assert connector.calls == 1
    assert gateway.calls == 1

    async with db_factory() as session:
        stored_run = await session.get(Run, run_id)
        assert stored_run is not None
        assert stored_run.status == RunStatus.COMPLETED_WITH_WARNINGS.value
        assert stored_run.actual_cost_usd == SCREENING_COST
        assert stored_run.dataset_version_id is not None
        assert any(
            item["code"] == "EXTRACTION_DEFERRED"
            for item in stored_run.warnings_json
        )

        dataset = await session.get(DatasetVersion, stored_run.dataset_version_id)
        assert dataset is not None
        assert dataset.version_number == 1
        assert dataset.kind == "CANDIDATE"
        assert dataset.status == "REVIEWED"

        stored_watch = await session.get(Watch, watch_id)
        assert stored_watch is not None
        assert stored_watch.current_dataset_version_id == dataset.id
        assert stored_watch.latest_reviewed_version_id == dataset.id
        assert stored_watch.status == WatchStatus.ACTIVE.value

        stages = (
            await session.scalars(select(RunStage).where(RunStage.run_id == run_id))
        ).all()
        by_name = {stage.stage: stage.status for stage in stages}
        assert by_name["SCREENING"] == StageStatus.SUCCEEDED.value
        assert by_name["EXTRACTING"] == StageStatus.SKIPPED.value
        assert by_name["VERIFYING"] == StageStatus.SKIPPED.value
        assert by_name["PUBLISHING"] == StageStatus.SUCCEEDED.value

        job = await session.scalar(
            select(Job).where(Job.payload["run_id"].astext == str(run_id))
        )
        assert job is not None
        assert job.status == JobStatus.SUCCEEDED.value
        assert await count(session, DatasetVersion) == 1


@pytest.mark.asyncio
async def test_execute_baseline_does_not_publish_after_archive_during_screening(
    db_session, db_factory
):
    watch = await make_active_watch(db_session)
    watch_id = watch.id
    run = await create_baseline_run(db_session, watch, budget_limit_usd=Decimal("1"))
    run_id = run.id

    connector = FakeConnector()
    gateway = ArchiveWatchGateway(db_factory, watch_id)
    handlers = build_handlers(make_services(gateway, connector))
    assert await run_available_once(db_factory, handlers, worker_id="test") is True
    assert connector.calls == 1
    assert gateway.calls == 1

    async with db_factory() as session:
        stored_run = await session.get(Run, run_id)
        assert stored_run is not None
        assert stored_run.status == RunStatus.FAILED.value
        assert stored_run.actual_cost_usd == SCREENING_COST
        assert stored_run.dataset_version_id is None
        assert any(
            item["code"] == "RUN_FAILED"
            and "WATCH_ARCHIVED" in item["message"]
            for item in stored_run.warnings_json
        )
        assert await count(session, DatasetVersion) == 0

        stored_watch = await session.get(Watch, watch_id)
        assert stored_watch is not None
        assert stored_watch.status == WatchStatus.ARCHIVED.value
        assert stored_watch.current_dataset_version_id is None
        assert stored_watch.latest_reviewed_version_id is None

        stages = (
            await session.scalars(select(RunStage).where(RunStage.run_id == run_id))
        ).all()
        by_name = {stage.stage: stage for stage in stages}
        assert by_name["SCREENING"].status == StageStatus.SUCCEEDED.value
        assert by_name["EXTRACTING"].status == StageStatus.SKIPPED.value
        assert by_name["VERIFYING"].status == StageStatus.SKIPPED.value
        assert by_name["PUBLISHING"].status == StageStatus.FAILED.value
        assert by_name["PUBLISHING"].attempts == 1

        job = await session.scalar(
            select(Job).where(Job.payload["run_id"].astext == str(run_id))
        )
        assert job is not None
        assert job.status == JobStatus.FAILED.value
        assert "PublishError: WATCH_ARCHIVED" in (job.last_error or "")
