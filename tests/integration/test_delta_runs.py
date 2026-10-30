import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from researchflow.config import Settings
from researchflow.connectors.base import ConnectorCapabilities, SearchPage, SourcePaper
from researchflow.db import get_session
from researchflow.enums import PlanStatus, RunStatus, SchemaStatus, WatchStatus
from researchflow.main import create_app
from researchflow.models import (
    DatasetVersion,
    ModelCall,
    PlanVersion,
    Run,
    RunPaper,
    RunSource,
    SchemaVersion,
    SourceCheckpoint,
    Watch,
    WatchPaper,
    utcnow,
)
from researchflow.runtime import Services
from researchflow.services.checkpoints import today_utc
from researchflow.services.compiler import FieldSpec, PlanDraft, PlanTimeRange, SourceQuery
from researchflow.services.publisher import publish_candidate_run
from researchflow.services.runs import (
    BaselineRunner,
    create_baseline_run,
    create_delta_run,
)
from researchflow.services.scheduling import enqueue_due_runs

RECORD_ID_PATTERN = re.compile(r'"record_id": "([0-9a-f-]{36})"')
SCREENING_COST = Decimal("0.000100")


class SessionOverride:
    def __init__(self, session):
        self.session = session

    async def __call__(self):
        yield self.session


class MutableConnector:
    name = "openalex"
    capabilities = ConnectorCapabilities(True, True, 25)

    def __init__(self, papers: list[SourcePaper]):
        self.papers = papers
        self.specs = []
        self.fail = False

    async def search(self, spec):
        self.specs.append(spec)
        if self.fail:
            raise RuntimeError("source unavailable")
        return SearchPage(papers=list(self.papers), next_cursor=None)


def memory_paper(
    record_id: str = "W1",
    *,
    title: str = "Memory for agents",
    doi: str = "10.1000/one",
) -> SourcePaper:
    return SourcePaper(
        source="openalex",
        source_record_id=record_id,
        title=title,
        abstract="We test a memory module for agents.",
        publication_date=date(2025, 1, 1),
        authors=["Ada"],
        doi=doi,
        arxiv_id=None,
        url=f"https://example.org/{record_id}",
        license="cc-by",
        oa_status="gold",
        venue=None,
        source_updated_at=datetime(2025, 1, 1, tzinfo=UTC),
        raw={"id": record_id},
    )


class FakeScreenGateway:
    def __init__(self) -> None:
        self.calls = 0

    async def complete_json(self, **kwargs):
        from researchflow.llm.gateway import LLMResult, LLMUsage
        from researchflow.llm.screen_agent import (
            ScreeningBatchResult,
            ScreeningDecisionItem,
        )

        self.calls += 1
        record_ids = RECORD_ID_PATTERN.findall(kwargs["user"])
        return LLMResult(
            content=ScreeningBatchResult(
                decisions=[
                    ScreeningDecisionItem(
                        record_id=record_id,
                        decision="INCLUDE",
                        criteria_hit=["must study memory"],
                        rationale="memory module",
                        confidence_band="HIGH",
                    )
                    for record_id in record_ids
                ]
            ),
            model=kwargs["model"],
            provider_model="fake",
            usage=LLMUsage(10, 0, 5),
            cost_usd=SCREENING_COST,
            request_id="fake-request",
            input_hash="h" * 64,
        )


def plan(*, to: date | None = None) -> PlanDraft:
    return PlanDraft(
        topic="Agent memory",
        summary="memory",
        concepts=["agent memory"],
        sources=["openalex"],
        time_range=PlanTimeRange(from_=date(2024, 1, 1), to=to),
        source_queries=[SourceQuery(source="openalex", query="agent memory")],
        inclusion_rules=["must study memory"],
        exclusion_rules=["not a research paper"],
        field_schema=[FieldSpec(key="memory_type", label="Memory type", type="string")],
        estimated_yield={"candidates_per_month": 1},
    )


def make_services(gateway, connector) -> Services:
    return Services(
        settings=Settings(
            _env_file=None,
            deepseek_api_key="test",
            screening_batch_size=10,
        ),
        gateway=gateway,
        connectors={"openalex": connector},
    )


async def make_active_watch(session, *, draft: PlanDraft | None = None) -> Watch:
    active_plan = draft or plan()
    watch = Watch(
        name="Agent memory",
        question="How do agents remember?",
        description="",
        sources=active_plan.sources,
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
        status=PlanStatus.ACTIVE.value,
        plan_json=active_plan.model_dump(mode="json"),
        validation_json={"valid": True, "errors": [], "warnings": []},
        pilot_json={"success": True},
        approved_at=utcnow(),
    )
    session.add(plan_row)
    await session.flush()
    schema = SchemaVersion(
        watch_id=watch.id,
        version=1,
        fields_json=[field.model_dump(mode="json") for field in active_plan.field_schema],
        status=SchemaStatus.ACTIVE.value,
        activated_at=utcnow(),
    )
    session.add(schema)
    await session.flush()
    watch.active_plan_version_id = plan_row.id
    watch.active_schema_version_id = schema.id
    await session.commit()
    return watch


async def run_and_publish(session, watch: Watch, services, *, mode: str) -> Run:
    factory = create_delta_run if mode == "DELTA" else create_baseline_run
    run = await factory(session, watch, budget_limit_usd=Decimal("1.00"))
    finished = await BaselineRunner(services).run(session, run.id)
    if finished.status == RunStatus.SCREENING.value:
        finished = await publish_candidate_run(session, finished.id)
    return finished


async def checkpoint_for(session, watch: Watch) -> SourceCheckpoint:
    checkpoint = await session.scalar(
        select(SourceCheckpoint)
        .where(SourceCheckpoint.watch_id == watch.id)
        .execution_options(populate_existing=True)
    )
    assert checkpoint is not None
    return checkpoint


async def watch_paper_for(session, watch: Watch, record_id: str) -> WatchPaper:
    from researchflow.models import PaperSource

    watch_paper = await session.scalar(
        select(WatchPaper)
        .join(PaperSource, PaperSource.paper_id == WatchPaper.paper_id)
        .where(
            WatchPaper.watch_id == watch.id,
            PaperSource.source == "openalex",
            PaperSource.source_record_id == record_id,
        )
        .execution_options(populate_existing=True)
    )
    assert watch_paper is not None
    return watch_paper


@pytest.mark.asyncio
async def test_baseline_seeds_checkpoint_and_delta_uses_lagged_window(db_session):
    watch = await make_active_watch(db_session)
    connector = MutableConnector([memory_paper()])
    gateway = FakeScreenGateway()
    services = make_services(gateway, connector)

    baseline = await run_and_publish(db_session, watch, services, mode="BASELINE")
    assert baseline.status == RunStatus.COMPLETED_WITH_WARNINGS.value
    checkpoint = await checkpoint_for(db_session, watch)
    assert checkpoint.high_watermark == today_utc()
    assert checkpoint.last_success_at is not None

    connector.papers = []
    delta = await run_and_publish(db_session, watch, services, mode="DELTA")
    assert delta.status == RunStatus.COMPLETED_WITH_WARNINGS.value

    source = await db_session.scalar(
        select(RunSource)
        .where(RunSource.run_id == delta.id)
        .execution_options(populate_existing=True)
    )
    assert source is not None
    assert source.window_from == today_utc() - timedelta(days=14)
    assert source.window_to == today_utc() - timedelta(days=2)
    assert source.records_new == 0
    assert source.records_known == 0
    assert gateway.calls == 1
    assert connector.specs[-1].date_from == source.window_from
    assert connector.specs[-1].date_to == source.window_to


@pytest.mark.asyncio
async def test_delta_skips_known_papers_without_screening_or_republishing(db_session):
    watch = await make_active_watch(db_session)
    connector = MutableConnector([memory_paper()])
    gateway = FakeScreenGateway()
    services = make_services(gateway, connector)

    baseline = await run_and_publish(db_session, watch, services, mode="BASELINE")
    assert baseline.dataset_version_id is not None

    delta = await run_and_publish(db_session, watch, services, mode="DELTA")
    assert delta.actual_cost_usd == Decimal("0")
    assert delta.dataset_version_id is None
    assert gateway.calls == 1
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(RunPaper)
            .where(RunPaper.run_id == delta.id)
        )
        == 0
    )

    source = await db_session.scalar(
        select(RunSource)
        .where(RunSource.run_id == delta.id)
        .execution_options(populate_existing=True)
    )
    assert source is not None
    assert source.records_known == 1
    assert source.records_new == 0
    warning_codes = {item["code"] for item in delta.warnings_json}
    assert "DELTA_NO_NEW_PAPERS" in warning_codes
    assert "NO_NEW_INCLUDED_PAPERS" in warning_codes

    watch_paper = await watch_paper_for(db_session, watch, "W1")
    assert watch_paper.inclusion_status == "INCLUDED"
    assert watch_paper.decision_source == "AUTO"
    assert (
        await db_session.scalar(select(func.count()).select_from(DatasetVersion)) == 1
    )
    assert (
        await db_session.scalar(select(func.count()).select_from(ModelCall)) == 1
    )


@pytest.mark.asyncio
async def test_delta_preserves_human_decisions_without_screening(db_session):
    watch = await make_active_watch(db_session)
    connector = MutableConnector([memory_paper()])
    gateway = FakeScreenGateway()
    services = make_services(gateway, connector)

    await run_and_publish(db_session, watch, services, mode="BASELINE")
    watch_paper = await watch_paper_for(db_session, watch, "W1")
    watch_paper.inclusion_status = "EXCLUDED"
    watch_paper.decision_source = "HUMAN"
    await db_session.commit()

    delta = await run_and_publish(db_session, watch, services, mode="DELTA")
    assert delta.actual_cost_usd == Decimal("0")
    assert gateway.calls == 1
    await db_session.refresh(watch_paper)
    assert watch_paper.inclusion_status == "EXCLUDED"
    assert watch_paper.decision_source == "HUMAN"
    source = await db_session.scalar(
        select(RunSource).where(RunSource.run_id == delta.id)
    )
    assert source is not None
    assert source.records_known == 1


@pytest.mark.asyncio
async def test_delta_retries_pending_papers(db_session):
    watch = await make_active_watch(db_session)
    connector = MutableConnector([memory_paper()])
    gateway = FakeScreenGateway()
    services = make_services(gateway, connector)

    await run_and_publish(db_session, watch, services, mode="BASELINE")
    watch_paper = await watch_paper_for(db_session, watch, "W1")
    watch_paper.inclusion_status = "PENDING"
    watch_paper.decision_source = "AUTO"
    await db_session.commit()

    delta = await run_and_publish(db_session, watch, services, mode="DELTA")
    assert gateway.calls == 2
    assert delta.actual_cost_usd == SCREENING_COST
    run_papers = (
        await db_session.scalars(select(RunPaper).where(RunPaper.run_id == delta.id))
    ).all()
    assert len(run_papers) == 1
    assert run_papers[0].screening_status == "INCLUDED"
    await db_session.refresh(watch_paper)
    assert watch_paper.inclusion_status == "INCLUDED"
    source = await db_session.scalar(
        select(RunSource).where(RunSource.run_id == delta.id)
    )
    assert source is not None
    assert source.records_known == 0
    assert source.records_new == 1


@pytest.mark.asyncio
async def test_delta_new_paper_publishes_cumulative_dataset(db_session):
    watch = await make_active_watch(db_session)
    connector = MutableConnector([memory_paper()])
    gateway = FakeScreenGateway()
    services = make_services(gateway, connector)

    first = await run_and_publish(db_session, watch, services, mode="BASELINE")
    first_dataset_id = first.dataset_version_id
    assert first_dataset_id is not None

    connector.papers = [
        memory_paper(),
        memory_paper("W2", title="Agent memory revisited", doi="10.1000/two"),
    ]
    delta = await run_and_publish(db_session, watch, services, mode="DELTA")
    assert gateway.calls == 2
    assert delta.dataset_version_id is not None
    assert delta.dataset_version_id != first_dataset_id

    run_papers = (
        await db_session.scalars(select(RunPaper).where(RunPaper.run_id == delta.id))
    ).all()
    assert len(run_papers) == 1
    assert run_papers[0].screening_status == "INCLUDED"

    source = await db_session.scalar(
        select(RunSource).where(RunSource.run_id == delta.id)
    )
    assert source is not None
    assert source.records_known == 1
    assert source.records_new == 1

    old_dataset = await db_session.get(DatasetVersion, first_dataset_id)
    new_dataset = await db_session.get(DatasetVersion, delta.dataset_version_id)
    assert old_dataset is not None
    assert new_dataset is not None
    assert old_dataset.status == "SUPERSEDED"
    assert new_dataset.version_number == 2
    assert new_dataset.counts_json["candidates"] == 2
    assert new_dataset.counts_json["included"] == 2
    assert [paper["title"] for paper in new_dataset.manifest_json["papers"]] == [
        "Agent memory revisited",
        "Memory for agents",
    ]
    await db_session.refresh(watch)
    assert watch.current_dataset_version_id == new_dataset.id


@pytest.mark.asyncio
async def test_failed_delta_does_not_advance_checkpoint(db_session):
    watch = await make_active_watch(db_session)
    connector = MutableConnector([memory_paper()])
    gateway = FakeScreenGateway()
    services = make_services(gateway, connector)

    await run_and_publish(db_session, watch, services, mode="BASELINE")
    checkpoint = await checkpoint_for(db_session, watch)
    seeded_date = today_utc() - timedelta(days=20)
    checkpoint.high_watermark = seeded_date
    await db_session.commit()
    previous_success = checkpoint.last_success_at

    connector.fail = True
    delta = await run_and_publish(db_session, watch, services, mode="DELTA")
    assert delta.status == RunStatus.FAILED.value
    checkpoint = await checkpoint_for(db_session, watch)
    assert checkpoint.high_watermark == seeded_date
    assert checkpoint.last_success_at == previous_success
    source = await db_session.scalar(
        select(RunSource).where(RunSource.run_id == delta.id)
    )
    assert source is not None
    assert source.status == "FAILED"


@pytest.mark.asyncio
async def test_delta_skips_fully_covered_fixed_plan_window(db_session):
    fixed_to = date(2025, 6, 1)
    watch = await make_active_watch(db_session, draft=plan(to=fixed_to))
    connector = MutableConnector([memory_paper()])
    gateway = FakeScreenGateway()
    services = make_services(gateway, connector)

    await run_and_publish(db_session, watch, services, mode="BASELINE")
    calls_after_baseline = len(connector.specs)

    delta = await run_and_publish(db_session, watch, services, mode="DELTA")
    assert len(connector.specs) == calls_after_baseline
    assert gateway.calls == 1
    source = await db_session.scalar(
        select(RunSource).where(RunSource.run_id == delta.id)
    )
    assert source is not None
    assert source.status == "SKIPPED"
    assert source.coverage_gap_json["reason"] == "PLAN_WINDOW_COVERED"
    warning_codes = {item["code"] for item in delta.warnings_json}
    assert "PLAN_WINDOW_COVERED" in warning_codes
    assert "DELTA_NO_NEW_PAPERS" in warning_codes


@pytest.mark.asyncio
async def test_delta_api_requires_baseline_then_accepts_delta(db_session):
    watch = await make_active_watch(db_session)
    watch_id = watch.id
    connector = MutableConnector([memory_paper()])
    gateway = FakeScreenGateway()
    services = make_services(gateway, connector)
    app = create_app(services=services)
    app.dependency_overrides[get_session] = SessionOverride(db_session)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        rejected = await client.post(
            f"/api/v1/watches/{watch.id}/runs", json={"mode": "DELTA"}
        )

    assert rejected.status_code == 409
    assert rejected.json() == {"code": "DELTA_REQUIRES_BASELINE"}

    watch = await db_session.get(Watch, watch_id)
    assert watch is not None
    await run_and_publish(db_session, watch, services, mode="BASELINE")

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        accepted = await client.post(
            f"/api/v1/watches/{watch.id}/runs", json={"mode": "DELTA"}
        )

    assert accepted.status_code == 202
    body = accepted.json()
    assert body["mode"] == "DELTA"
    assert body["trigger_type"] == "MANUAL"
    assert body["status"] == "QUEUED"


async def configure_schedule(
    session,
    watch_id,
    *,
    frequency: str = "daily",
    at: str = "09:00",
    catch_up: bool = False,
) -> None:
    watch = await session.get(Watch, watch_id)
    assert watch is not None
    watch.schedule_json = {
        "frequency": frequency,
        "day": "SUN",
        "time": at,
        "timezone": "Asia/Shanghai",
        "catch_up": catch_up,
    }
    await session.commit()


@pytest.mark.asyncio
async def test_scheduler_creates_one_delta_per_due_daily_occurrence(
    db_session, db_factory
):
    watch = await make_active_watch(db_session)
    watch_id = watch.id
    connector = MutableConnector([memory_paper()])
    gateway = FakeScreenGateway()
    services = make_services(gateway, connector)
    await run_and_publish(db_session, watch, services, mode="BASELINE")
    calls_after_baseline = len(connector.specs)
    await configure_schedule(db_session, watch_id)

    now = datetime(2026, 10, 28, 9, 5, tzinfo=ZoneInfo("Asia/Shanghai"))
    created = await enqueue_due_runs(db_factory, services, now=now)
    assert len(created) == 1

    scheduled = await db_session.get(Run, created[0])
    assert scheduled is not None
    assert scheduled.mode == "DELTA"
    assert scheduled.trigger_type == "SCHEDULE"
    assert scheduled.status == "QUEUED"
    assert scheduled.idempotency_key is not None
    assert scheduled.idempotency_key.startswith(f"sched:{watch_id}:")
    assert scheduled.idempotency_key.endswith(":DELTA")

    duplicate = await enqueue_due_runs(db_factory, services, now=now)
    assert duplicate == []
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(Run)
            .where(Run.watch_id == watch_id, Run.trigger_type == "SCHEDULE")
        )
        == 1
    )
    assert len(connector.specs) == calls_after_baseline


@pytest.mark.asyncio
async def test_scheduler_skips_missed_daily_run_outside_grace_by_default(
    db_session, db_factory
):
    watch = await make_active_watch(db_session)
    watch_id = watch.id
    connector = MutableConnector([memory_paper()])
    gateway = FakeScreenGateway()
    services = make_services(gateway, connector)
    await run_and_publish(db_session, watch, services, mode="BASELINE")
    await configure_schedule(db_session, watch_id)

    now = datetime(2026, 10, 28, 9, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert await enqueue_due_runs(db_factory, services, now=now) == []
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(Run)
            .where(Run.watch_id == watch_id, Run.trigger_type == "SCHEDULE")
        )
        == 0
    )


@pytest.mark.asyncio
async def test_scheduler_catches_up_when_requested(db_session, db_factory):
    watch = await make_active_watch(db_session)
    watch_id = watch.id
    connector = MutableConnector([memory_paper()])
    gateway = FakeScreenGateway()
    services = make_services(gateway, connector)
    await run_and_publish(db_session, watch, services, mode="BASELINE")
    await configure_schedule(db_session, watch_id, catch_up=True)

    now = datetime(2026, 10, 28, 13, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    created = await enqueue_due_runs(db_factory, services, now=now)
    assert len(created) == 1


@pytest.mark.asyncio
async def test_watch_ui_offers_delta_and_saves_daily_schedule(db_session):
    watch = await make_active_watch(db_session)
    watch_id = watch.id
    connector = MutableConnector([memory_paper()])
    gateway = FakeScreenGateway()
    services = make_services(gateway, connector)
    await run_and_publish(db_session, watch, services, mode="BASELINE")
    delta = await run_and_publish(db_session, watch, services, mode="DELTA")

    app = create_app(services=services)
    app.dependency_overrides[get_session] = SessionOverride(db_session)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        page = await client.get(f"/watches/{watch_id}")
        assert page.status_code == 200
        assert "立即检查新论文" in page.text
        assert "检查计划" in page.text
        assert "增量检查点" in page.text
        assert "已知跳过" in page.text

        saved = await client.post(
            f"/watches/{watch_id}/schedule",
            data={
                "frequency": "daily",
                "day": "SUN",
                "time": "07:30",
                "catch_up": "1",
            },
        )
        assert saved.status_code == 303
        assert saved.headers["location"].endswith("?saved=schedule")

        stored = await db_session.get(Watch, watch_id)
        assert stored is not None
        await db_session.refresh(stored)
        assert stored.schedule_json["frequency"] == "daily"
        assert stored.schedule_json["time"] == "07:30"
        assert stored.schedule_json["catch_up"] is True

        rejected = await client.post(
            f"/watches/{watch_id}/schedule",
            data={"frequency": "weekly", "day": "FUNDAY", "time": "07:30"},
        )
        assert rejected.status_code == 303
        assert rejected.headers["location"].endswith("?error=schedule")
        await db_session.refresh(stored)
        assert stored.schedule_json["frequency"] == "daily"

        run_page = await client.get(f"/runs/{delta.id}")
        assert run_page.status_code == 200
        assert "已知跳过" in run_page.text
        assert "DELTA" in run_page.text


@pytest.mark.asyncio
async def test_scheduler_ignores_paused_watches(db_session, db_factory):
    watch = await make_active_watch(db_session)
    watch_id = watch.id
    connector = MutableConnector([memory_paper()])
    gateway = FakeScreenGateway()
    services = make_services(gateway, connector)
    await run_and_publish(db_session, watch, services, mode="BASELINE")
    await configure_schedule(db_session, watch_id)
    watch = await db_session.get(Watch, watch_id)
    assert watch is not None
    watch.status = WatchStatus.PAUSED.value
    await db_session.commit()

    now = datetime(2026, 10, 28, 9, 5, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert await enqueue_due_runs(db_factory, services, now=now) == []
