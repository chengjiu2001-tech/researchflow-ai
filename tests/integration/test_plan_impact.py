import json
import re
from datetime import date, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from researchflow.config import Settings
from researchflow.db import get_session
from researchflow.enums import (
    DecisionSource,
    PlanStatus,
    RunMode,
    RunStatus,
    ScreeningStatus,
    WatchStatus,
)
from researchflow.llm.gateway import LLMResult, LLMUsage
from researchflow.llm.screen_agent import (
    ScreeningBatchResult,
    ScreeningDecisionItem,
)
from researchflow.main import create_app
from researchflow.models import (
    DatasetVersion,
    Job,
    ModelCall,
    Paper,
    PlanVersion,
    Run,
    RunPaper,
    SchemaVersion,
    SourceCheckpoint,
    Watch,
    WatchPaper,
    utcnow,
)
from researchflow.runtime import Services
from researchflow.services.app_settings import get_or_create_app_settings
from researchflow.services.checkpoints import checkpoint_query_hash, today_utc
from researchflow.services.compiler import FieldSpec, PlanDraft, PlanTimeRange, SourceQuery
from researchflow.services.impact import IMPACT_PREVIEW_TTL
from researchflow.services.publisher import publish_candidate_run
from researchflow.services.runs import BaselineRunner

RECORD_ID_PATTERN = re.compile(r'"record_id": "([0-9a-f-]{36})"')
SCREENING_COST = Decimal("0.000100")


class SessionOverride:
    def __init__(self, session):
        self.session = session

    async def __call__(self):
        yield self.session


class NeverCalledGateway:
    async def complete_json(self, **kwargs):
        raise AssertionError("gateway must not be called")


class ScreeningGateway:
    def __init__(self) -> None:
        self.calls = 0

    async def complete_json(self, **kwargs):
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


def plan_draft(query: str = "agent memory") -> PlanDraft:
    return PlanDraft(
        topic="Agent memory",
        summary="memory",
        concepts=["agent memory"],
        sources=["openalex"],
        time_range=PlanTimeRange(from_=date(2024, 1, 1), to=None),
        source_queries=[SourceQuery(source="openalex", query=query)],
        inclusion_rules=["must study memory"],
        exclusion_rules=["not a research paper"],
        field_schema=[FieldSpec(key="memory_type", label="Memory type", type="string")],
        estimated_yield={"candidates_per_month": 1},
    )


def make_services(gateway=None) -> Services:
    return Services(
        settings=Settings(
            _env_file=None,
            deepseek_api_key="test",
            screening_batch_size=10,
        ),
        gateway=gateway or NeverCalledGateway(),
        connectors={},
    )


def make_app(services: Services, session):
    app = create_app(services=services)
    app.dependency_overrides[get_session] = SessionOverride(session)
    return app


def make_client(services: Services, session):
    return AsyncClient(
        transport=ASGITransport(app=make_app(services, session)),
        base_url="http://test",
    )


async def make_paper(session, title: str) -> Paper:
    paper = Paper(
        title=title,
        abstract="We test a memory module for agents.",
        publication_date=date(2025, 1, 1),
        authors=["Ada"],
        url=f"https://example.org/{title.replace(' ', '-')}",
    )
    session.add(paper)
    await session.flush()
    return paper


async def seed_library(session) -> tuple[Watch, PlanVersion, dict[str, Paper]]:
    watch = Watch(
        name="Agent memory",
        question="How do agents remember?",
        description="",
        sources=["openalex"],
        time_range={"from": "2024-01-01", "to": None},
        schedule_json={},
        budget_json={"rescreen_usd": 2.0, "baseline_usd": 7.5},
        status=WatchStatus.ACTIVE.value,
    )
    session.add(watch)
    await session.flush()

    active_draft = plan_draft()
    active_plan = PlanVersion(
        watch_id=watch.id,
        version=1,
        status=PlanStatus.ACTIVE.value,
        plan_json=active_draft.model_dump(mode="json", by_alias=True),
        validation_json={"valid": True, "errors": [], "warnings": []},
        pilot_json={"success": True, "unique_candidates": 5},
        approved_at=utcnow(),
    )
    session.add(active_plan)
    await session.flush()
    watch.active_plan_version_id = active_plan.id

    run = Run(
        watch_id=watch.id,
        mode=RunMode.BASELINE.value,
        status=RunStatus.COMPLETED_WITH_WARNINGS.value,
        plan_version_id=active_plan.id,
        budget_limit_usd=Decimal("5.00"),
        snapshot_json={},
        started_at=utcnow(),
        finished_at=utcnow(),
    )
    session.add(run)
    await session.flush()

    dataset = DatasetVersion(
        watch_id=watch.id,
        version_number=1,
        run_id=run.id,
        kind="CANDIDATE",
        status="REVIEWED",
        counts_json={"candidates": 5, "included": 2, "excluded": 2, "borderline": 1},
        manifest_json={},
        reviewed_at=utcnow(),
    )
    session.add(dataset)
    await session.flush()
    watch.current_dataset_version_id = dataset.id
    watch.latest_reviewed_version_id = dataset.id

    specs = {
        "auto_pending": (ScreeningStatus.PENDING.value, DecisionSource.AUTO.value),
        "auto_included": (ScreeningStatus.INCLUDED.value, DecisionSource.AUTO.value),
        "auto_borderline": (ScreeningStatus.BORDERLINE.value, DecisionSource.AUTO.value),
        "human_excluded": (ScreeningStatus.EXCLUDED.value, DecisionSource.HUMAN.value),
        "human_included": (ScreeningStatus.INCLUDED.value, DecisionSource.HUMAN.value),
    }
    papers: dict[str, Paper] = {}
    for name, (status, source) in specs.items():
        paper = await make_paper(session, f"Memory paper {name}")
        papers[name] = paper
        session.add(
            WatchPaper(
                watch_id=watch.id,
                paper_id=paper.id,
                inclusion_status=status,
                decision_source=source,
                last_evaluated_plan_version_id=active_plan.id,
            )
        )

    session.add(
        SourceCheckpoint(
            watch_id=watch.id,
            source="openalex",
            query_hash=checkpoint_query_hash(active_draft.source_queries[0], active_draft),
            plan_version_id=active_plan.id,
            high_watermark=date(2024, 1, 1),
            overlap_days=14,
            last_success_at=utcnow(),
        )
    )
    await session.commit()
    return watch, active_plan, papers


async def add_replacement_plan(
    session,
    watch: Watch,
    *,
    query: str = "agent memory revised",
    pilot_success: bool = True,
) -> PlanVersion:
    plan = PlanVersion(
        watch_id=watch.id,
        version=2,
        status=PlanStatus.VALIDATED.value,
        plan_json=plan_draft(query).model_dump(mode="json", by_alias=True),
        validation_json={"valid": True, "errors": [], "warnings": []},
        pilot_json={"success": pilot_success, "unique_candidates": 3},
        impact_preview_json={},
    )
    session.add(plan)
    await session.commit()
    await session.refresh(plan)
    return plan


async def preview_via_api(client: AsyncClient, watch: Watch, version: int = 2) -> dict:
    response = await client.post(
        f"/api/v1/watches/{watch.id}/plans/{version}/impact-preview"
    )
    assert response.status_code == 200, response.text
    return response.json()["impact_preview"]


async def approve_via_api(
    client: AsyncClient,
    watch: Watch,
    *,
    apply_mode: str | None,
    preview_id: str | None,
    version: int = 2,
):
    body = {}
    if apply_mode is not None:
        body["apply_mode"] = apply_mode
    if preview_id is not None:
        body["preview_id"] = preview_id
    return await client.post(
        f"/api/v1/watches/{watch.id}/plans/{version}/approve", json=body
    )


@pytest.mark.asyncio
async def test_impact_preview_counts_and_future_only_apply(db_session):
    watch, active_plan, _ = await seed_library(db_session)
    replacement = await add_replacement_plan(db_session, watch)
    services = make_services()

    async with make_client(services, db_session) as client:
        preview = await preview_via_api(client, watch)

        assert preview["preview_id"]
        assert preview["plan_version_id"] == str(replacement.id)
        assert preview["counts"] == {"total": 5, "auto": 3, "human": 2}
        assert preview["status_counts"] == {
            "PENDING": 1,
            "INCLUDED": 2,
            "EXCLUDED": 1,
            "BORDERLINE": 1,
            "FAILED": 0,
        }
        assert preview["rescreen"] == {
            "eligible": 3,
            "protected_human": 2,
            "estimated_screening_calls": 1,
            "estimated_screening_usd": 3 * 0.0005,
            "estimated_screening_minutes": 1,
        }
        assert preview["apply_modes"] == [
            "FUTURE_ONLY",
            "RESCREEN_EXISTING",
            "REBUILD_BASELINE",
        ]

        detail = await client.get(f"/api/v1/watches/{watch.id}/plans/2")
        assert detail.json()["impact_preview"]["preview_id"] == preview["preview_id"]

        approved = await approve_via_api(
            client,
            watch,
            apply_mode="FUTURE_ONLY",
            preview_id=preview["preview_id"],
        )

    assert approved.status_code == 200, approved.text
    assert approved.json()["run_id"] is None
    assert approved.json()["run_mode"] is None

    await db_session.refresh(watch)
    await db_session.refresh(active_plan)
    await db_session.refresh(replacement)
    assert replacement.status == PlanStatus.ACTIVE.value
    assert active_plan.status == PlanStatus.SUPERSEDED.value
    assert watch.current_dataset_version_id is not None
    run_count = await db_session.scalar(select(func.count()).select_from(Run))
    assert run_count == 1  # only the seeded historical run

    replacement_draft = PlanDraft.model_validate(replacement.plan_json)
    checkpoint = await db_session.scalar(
        select(SourceCheckpoint).where(
            SourceCheckpoint.watch_id == watch.id,
            SourceCheckpoint.query_hash == checkpoint_query_hash(
                replacement_draft.source_queries[0], replacement_draft
            ),
        )
    )
    assert checkpoint is not None
    assert checkpoint.high_watermark == today_utc()
    assert checkpoint.plan_version_id == replacement.id


@pytest.mark.asyncio
async def test_apply_with_dataset_requires_fresh_unchanged_preview(db_session):
    watch, _, papers = await seed_library(db_session)
    await add_replacement_plan(db_session, watch)
    auto_pending_id = papers["auto_pending"].id
    services = make_services()

    async with make_client(services, db_session) as client:
        missing = await approve_via_api(
            client, watch, apply_mode=None, preview_id=None
        )
        assert missing.status_code == 409
        assert missing.json()["code"] == "IMPACT_PREVIEW_REQUIRED"
        await db_session.refresh(watch)

        preview = await preview_via_api(client, watch)

        pending = await db_session.scalar(
            select(WatchPaper).where(
                WatchPaper.watch_id == watch.id,
                WatchPaper.paper_id == auto_pending_id,
            )
        )
        assert pending is not None
        pending.inclusion_status = ScreeningStatus.INCLUDED.value
        await db_session.commit()

        stale_counts = await approve_via_api(
            client,
            watch,
            apply_mode="FUTURE_ONLY",
            preview_id=preview["preview_id"],
        )
        assert stale_counts.status_code == 409
        assert stale_counts.json()["code"] == "IMPACT_PREVIEW_STALE"
        await db_session.refresh(watch)

        regenerated = await preview_via_api(client, watch)
        plan = await db_session.get(
            PlanVersion,
            uuid_of(regenerated["plan_version_id"]),
            populate_existing=True,
        )
        assert plan is not None
        expired = dict(plan.impact_preview_json)
        expired["expires_at"] = (
            utcnow() - IMPACT_PREVIEW_TTL - timedelta(minutes=1)
        ).isoformat()
        plan.impact_preview_json = expired
        await db_session.commit()

        expired_response = await approve_via_api(
            client,
            watch,
            apply_mode="FUTURE_ONLY",
            preview_id=regenerated["preview_id"],
        )
        assert expired_response.status_code == 409
        assert expired_response.json()["code"] == "IMPACT_PREVIEW_STALE"

    schema_count = await db_session.scalar(
        select(func.count()).select_from(SchemaVersion)
    )
    assert schema_count == 0


def uuid_of(value: str):
    import uuid

    return uuid.UUID(value)


@pytest.mark.asyncio
async def test_rescreen_existing_queues_backfill_and_preserves_human_decisions(
    db_session,
):
    watch, _, papers = await seed_library(db_session)
    await add_replacement_plan(db_session, watch)
    services = make_services()
    auto_ids = {
        str(papers["auto_pending"].id),
        str(papers["auto_included"].id),
        str(papers["auto_borderline"].id),
    }

    async with make_client(services, db_session) as client:
        preview = await preview_via_api(client, watch)
        approved = await approve_via_api(
            client,
            watch,
            apply_mode="RESCREEN_EXISTING",
            preview_id=preview["preview_id"],
        )

    assert approved.status_code == 200, approved.text
    assert approved.json()["run_mode"] == RunMode.BACKFILL.value
    run_id = approved.json()["run_id"]
    assert run_id is not None

    run = await db_session.get(Run, uuid_of(run_id))
    assert run is not None
    assert run.mode == RunMode.BACKFILL.value
    assert run.backfill_kind == "SCREENING"
    assert set(run.target_paper_ids) == auto_ids
    assert Decimal(run.budget_limit_usd) == Decimal("2.0")
    assert run.snapshot_json["apply_mode"] == "RESCREEN_EXISTING"

    job = await db_session.scalar(
        select(Job).where(
            Job.kind == "execute_baseline",
            Job.payload["run_id"].astext == str(run.id),
        )
    )
    assert job is not None

    screening_gateway = ScreeningGateway()
    runner = BaselineRunner(make_services(screening_gateway))
    finished = await runner.run(db_session, run.id)
    assert finished.status == RunStatus.SCREENING.value
    assert screening_gateway.calls == 1

    run_papers = (
        await db_session.scalars(
            select(RunPaper).where(RunPaper.run_id == run.id)
        )
    ).all()
    assert {str(run_paper.paper_id) for run_paper in run_papers} == auto_ids
    assert all(
        run_paper.screening_status == ScreeningStatus.INCLUDED.value
        for run_paper in run_papers
    )

    published = await publish_candidate_run(db_session, run.id)
    assert published.dataset_version_id is not None

    human_excluded = await db_session.scalar(
        select(WatchPaper).where(
            WatchPaper.watch_id == watch.id,
            WatchPaper.paper_id == papers["human_excluded"].id,
        )
    )
    human_included = await db_session.scalar(
        select(WatchPaper).where(
            WatchPaper.watch_id == watch.id,
            WatchPaper.paper_id == papers["human_included"].id,
        )
    )
    assert human_excluded is not None
    assert human_included is not None
    assert human_excluded.inclusion_status == ScreeningStatus.EXCLUDED.value
    assert human_excluded.decision_source == DecisionSource.HUMAN.value
    assert human_included.inclusion_status == ScreeningStatus.INCLUDED.value
    assert human_included.decision_source == DecisionSource.HUMAN.value

    dataset = await db_session.get(DatasetVersion, published.dataset_version_id)
    assert dataset is not None
    assert dataset.version_number == 2
    assert dataset.counts_json["candidates"] == 5
    assert dataset.counts_json["included"] == 4


@pytest.mark.asyncio
async def test_rebuild_baseline_queues_full_baseline(db_session):
    watch, _, _ = await seed_library(db_session)
    await add_replacement_plan(db_session, watch)
    services = make_services()

    async with make_client(services, db_session) as client:
        preview = await preview_via_api(client, watch)
        approved = await approve_via_api(
            client,
            watch,
            apply_mode="REBUILD_BASELINE",
            preview_id=preview["preview_id"],
        )

    assert approved.status_code == 200, approved.text
    assert approved.json()["run_mode"] == RunMode.BASELINE.value
    run = await db_session.get(Run, uuid_of(approved.json()["run_id"]))
    assert run is not None
    assert run.mode == RunMode.BASELINE.value
    assert run.backfill_kind is None
    assert run.target_paper_ids == []
    assert Decimal(run.budget_limit_usd) == Decimal("7.5")
    assert run.snapshot_json["apply_mode"] == "REBUILD_BASELINE"


@pytest.mark.asyncio
async def test_new_watch_and_plan_edit_ui(db_session):
    services = make_services()
    watch, _, _ = await seed_library(db_session)

    async with make_client(services, db_session) as client:
        form_page = await client.get("/watches/new")
        assert form_page.status_code == 200
        assert "新建研究主题" in form_page.text
        assert "OpenAlex" in form_page.text
        assert "arXiv" in form_page.text

        invalid = await client.post(
            "/watches/new",
            data={
                "name": "Battery aging",
                "question": "How do batteries age?",
                "sources": [],
            },
        )
        assert invalid.status_code == 422
        assert "at least one source is required" in invalid.text

        created = await client.post(
            "/watches/new",
            data={
                "name": "Battery aging",
                "question": "How do batteries age?",
                "description": "",
                "sources": "openalex",
                "time_from": "2024-01-01",
                "time_to": "",
                "frequency": "weekly",
                "day": "SUN",
                "time": "20:00",
                "catch_up": "1",
                "weekly_usd": "3.0",
                "baseline_usd": "10.0",
                "hard_stop": "1",
            },
        )
        assert created.status_code == 303
        assert "saved=created" in created.headers["location"]

        created_page = await client.get(created.headers["location"])
        assert created_page.status_code == 200
        assert "主题已创建" in created_page.text

        edit_page = await client.get(f"/watches/{watch.id}/plans/1/edit")
        assert edit_page.status_code == 200
        assert "保存为新计划版本" in edit_page.text
        assert "agent memory" in edit_page.text

        saved = await client.post(
            f"/watches/{watch.id}/plans/1/edit",
            data={
                "topic": "Agent memory revised",
                "summary": "revised summary",
                "concepts": "agent memory\nretrieval",
                "time_from": "2024-01-01",
                "time_to": "",
                "inclusion_rules": "must study memory",
                "exclusion_rules": "not a research paper",
                "field_schema_json": json.dumps(
                    [
                        {
                            "key": "memory_type",
                            "label": "Memory type",
                            "type": "string",
                        }
                    ]
                ),
                "query_openalex": "agent memory revised",
            },
        )
        assert saved.status_code == 303
        assert "saved=plan" in saved.headers["location"]
        assert "version=2" in saved.headers["location"]

        saved_page = await client.get(saved.headers["location"])
        assert saved_page.status_code == 200
        assert "计划已保存为 v2" in saved_page.text
        assert "编辑计划" in saved_page.text

        invalid_json = await client.post(
            f"/watches/{watch.id}/plans/2/edit",
            data={
                "topic": "Broken",
                "summary": "",
                "concepts": "agent memory",
                "time_from": "2024-01-01",
                "time_to": "",
                "inclusion_rules": "must study memory",
                "exclusion_rules": "not a research paper",
                "field_schema_json": "{not json",
                "query_openalex": "agent memory revised",
            },
        )
        assert invalid_json.status_code == 422
        assert "计划内容未保存" in invalid_json.text

    new_watch = await db_session.scalar(
        select(Watch).where(Watch.name == "Battery aging")
    )
    assert new_watch is not None
    assert new_watch.status == WatchStatus.DRAFT.value

    revised = await db_session.scalar(
        select(PlanVersion).where(
            PlanVersion.watch_id == watch.id, PlanVersion.version == 2
        )
    )
    assert revised is not None
    assert revised.plan_json["topic"] == "Agent memory revised"
    assert revised.status == PlanStatus.VALIDATED.value
    plan_count = await db_session.scalar(
        select(func.count())
        .select_from(PlanVersion)
        .where(PlanVersion.watch_id == watch.id)
    )
    assert plan_count == 2


@pytest.mark.asyncio
async def test_watch_page_shows_preview_and_apply_actions(db_session):
    watch, _, papers = await seed_library(db_session)
    await add_replacement_plan(db_session, watch)
    services = make_services()

    async with make_client(services, db_session) as client:
        before = await client.get(f"/watches/{watch.id}")
        assert before.status_code == 200
        assert "生成影响预览" in before.text
        assert "应用：仅影响未来检查" not in before.text
        assert "编辑计划" in before.text

        preview = await preview_via_api(client, watch)

        after = await client.get(f"/watches/{watch.id}")
        assert after.status_code == 200
        assert "计划变更影响预览" in after.text
        assert "有效" in after.text
        assert "请先生成影响预览" in before.text
        assert "应用：仅影响未来检查" in after.text
        assert "应用：重筛现有自动结论" in after.text
        assert "应用：重建基线" in after.text
        assert preview["preview_id"] in after.text

        changed = await db_session.scalar(
            select(WatchPaper).where(
                WatchPaper.watch_id == watch.id,
                WatchPaper.paper_id == papers["auto_pending"].id,
            )
        )
        assert changed is not None
        changed.inclusion_status = ScreeningStatus.INCLUDED.value
        await db_session.commit()

        stale = await client.get(f"/watches/{watch.id}")
        assert stale.status_code == 200
        assert "已过期" in stale.text
        assert "应用：仅影响未来检查" not in stale.text
        assert "生成影响预览" in stale.text


async def exhaust_budget(db_session, watch, *, cap: str = "1.00") -> None:
    row = await get_or_create_app_settings(db_session)
    row.monthly_budget_usd = Decimal(cap)
    db_session.add(
        ModelCall(
            watch_id=watch.id,
            stage="PLAN",
            agent="planner",
            model="deepseek-v4-pro",
            provider_model="deepseek-v4-pro",
            cost_usd=Decimal(cap),
            prompt_version="plan.v2",
            input_hash=f"exhaust-{watch.id}",
            created_at=utcnow(),
        )
    )
    await db_session.commit()


@pytest.mark.parametrize(
    ("apply_mode", "requested"),
    [
        ("RESCREEN_EXISTING", "2.00"),
        ("REBUILD_BASELINE", "7.50"),
    ],
)
@pytest.mark.asyncio
async def test_plan_approval_budget_failure_rolls_back_every_write(
    db_session, apply_mode, requested
):
    watch, _, _ = await seed_library(db_session)
    replacement = await add_replacement_plan(db_session, watch)
    replacement_id = replacement.id
    watch_id = watch.id
    await exhaust_budget(db_session, watch)
    services = make_services()

    async with make_client(services, db_session) as client:
        preview = await preview_via_api(client, watch)
        response = await approve_via_api(
            client,
            watch,
            apply_mode=apply_mode,
            preview_id=preview["preview_id"],
        )

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "MONTHLY_BUDGET_EXHAUSTED"
    assert body["budget"]["requested_usd"] == requested

    await db_session.refresh(watch)
    await db_session.refresh(replacement)
    assert replacement.status == PlanStatus.VALIDATED.value
    assert watch.status == WatchStatus.ACTIVE.value
    assert watch.active_plan_version_id != replacement.id
    assert (
        await db_session.scalar(select(func.count()).select_from(SchemaVersion))
        == 0
    )
    assert await db_session.scalar(select(func.count()).select_from(Run)) == 1
    assert await db_session.scalar(select(func.count()).select_from(Job)) == 0
    assert (
        await db_session.scalar(
            select(func.count()).select_from(SourceCheckpoint)
        )
        == 1
    )
    run = await db_session.scalar(
        select(Run).where(Run.watch_id == watch_id)
    )
    assert run is not None
    plan = await db_session.get(PlanVersion, replacement_id)
    assert plan is not None


@pytest.mark.asyncio
async def test_future_only_approval_is_allowed_when_budget_is_exhausted(
    db_session,
):
    watch, _, _ = await seed_library(db_session)
    await add_replacement_plan(db_session, watch)
    await exhaust_budget(db_session, watch)
    services = make_services()

    async with make_client(services, db_session) as client:
        preview = await preview_via_api(client, watch)
        response = await approve_via_api(
            client,
            watch,
            apply_mode="FUTURE_ONLY",
            preview_id=preview["preview_id"],
        )

    assert response.status_code == 200
    assert response.json()["run_id"] is None


@pytest.mark.asyncio
async def test_rescreen_without_auto_papers_is_allowed_when_budget_is_exhausted(
    db_session,
):
    watch, _, _ = await seed_library(db_session)
    await add_replacement_plan(db_session, watch)
    papers = list(
        await db_session.scalars(
            select(WatchPaper).where(WatchPaper.watch_id == watch.id)
        )
    )
    for paper in papers:
        paper.decision_source = DecisionSource.HUMAN.value
    await db_session.commit()
    await exhaust_budget(db_session, watch)
    services = make_services()

    async with make_client(services, db_session) as client:
        preview = await preview_via_api(client, watch)
        assert preview["rescreen"]["eligible"] == 0
        response = await approve_via_api(
            client,
            watch,
            apply_mode="RESCREEN_EXISTING",
            preview_id=preview["preview_id"],
        )

    assert response.status_code == 200
    assert response.json()["run_id"] is None
    assert await db_session.scalar(select(func.count()).select_from(Run)) == 1
