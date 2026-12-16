import asyncio
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.config import Settings
from researchflow.connectors.arxiv import ArxivConnector
from researchflow.connectors.base import ConnectorCapabilities, SearchPage, SourcePaper
from researchflow.connectors.openalex import OpenAlexConnector
from researchflow.db import get_session
from researchflow.enums import PlanStatus, SchemaStatus, WatchStatus
from researchflow.jobs import run_available_once
from researchflow.llm.gateway import DeepSeekGateway, LLMResult, LLMUsage
from researchflow.main import create_app
from researchflow.models import (
    Job,
    ModelCall,
    Paper,
    PlanVersion,
    Run,
    SchemaVersion,
    Watch,
    WatchPaper,
)
from researchflow.runtime import Services, build_services
from researchflow.services.compiler import FieldSpec, PlanDraft, PlanTimeRange, SourceQuery
from researchflow.services.pilot import PilotError, run_pilot
from researchflow.services.plans import (
    ApprovalError,
    PlanError,
    activate_plan,
    create_plan_request,
    edit_plan,
    generate_plan_for_version,
)
from researchflow.services.worker_handlers import build_handlers


class SessionOverride:
    def __init__(self, session):
        self.session = session

    async def __call__(self):
        yield self.session


class ScriptedGateway:
    def __init__(self, plan: PlanDraft):
        self.plan = plan
        self.calls = 0

    async def complete_json(self, **kwargs):
        self.calls += 1
        return LLMResult(
            content=self.plan,
            model=kwargs["model"],
            provider_model="fake",
            usage=LLMUsage(10, 0, 5),
            cost_usd=Decimal("0.000010"),
            request_id="r",
            input_hash="h" * 64,
        )


class GatedGateway:
    """Signals when the paid call starts and blocks until the test releases it."""

    def __init__(self, plan: PlanDraft):
        self.plan = plan
        self.calls = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def complete_json(self, **kwargs):
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        return LLMResult(
            content=self.plan,
            model=kwargs["model"],
            provider_model="fake",
            usage=LLMUsage(10, 0, 5),
            cost_usd=Decimal("0.000010"),
            request_id="r",
            input_hash="h" * 64,
        )


class NeverCalledGateway:
    async def complete_json(self, **kwargs):
        raise AssertionError("gateway must not be called")


def source_paper(index: int) -> SourcePaper:
    return SourcePaper(
        source="openalex",
        source_record_id=f"W{index}",
        title=f"Memory for agents {index}",
        abstract="We test memory.",
        publication_date=date(2025, 1, 1),
        authors=["A"],
        doi=f"10.1000/{index}",
        arxiv_id=None,
        url=f"https://example.org/{index}",
        license="cc-by",
        oa_status="gold",
        venue=None,
        source_updated_at=datetime(2025, 1, 1, tzinfo=UTC),
        raw={"id": f"W{index}"},
    )


class FakeConnector:
    name = "openalex"
    capabilities = ConnectorCapabilities(True, True, 100)

    def __init__(self):
        self.calls = 0

    async def search(self, spec):
        self.calls += 1
        return SearchPage(papers=[source_paper(1)], next_cursor=None)


class EmptyConnector:
    name = "openalex"
    capabilities = ConnectorCapabilities(True, True, 100)

    def __init__(self):
        self.calls = 0

    async def search(self, spec):
        self.calls += 1
        return SearchPage(papers=[], next_cursor=None)


class OverReturningConnector:
    name = "openalex"
    capabilities = ConnectorCapabilities(True, True, 100)

    def __init__(self, count: int = 30):
        self.calls = 0
        self.count = count

    async def search(self, spec):
        self.calls += 1
        # A connector that ignores page_size must not grow the pilot.
        return SearchPage(
            papers=[source_paper(index) for index in range(self.count)],
            next_cursor=None,
        )


class ArchivingConnector:
    name = "openalex"
    capabilities = ConnectorCapabilities(True, True, 100)

    def __init__(self, session_factory, watch_id):
        self.session_factory = session_factory
        self.watch_id = watch_id
        self.calls = 0

    async def search(self, spec):
        self.calls += 1
        async with self.session_factory() as session:
            watch = await session.get(Watch, self.watch_id)
            assert watch is not None
            watch.status = WatchStatus.ARCHIVED.value
            await session.commit()
        return SearchPage(papers=[source_paper(1)], next_cursor=None)


class ConcurrentSuccessConnector:
    """Commits a successful pilot for the plan while run_pilot is searching."""

    name = "openalex"
    capabilities = ConnectorCapabilities(True, True, 100)

    def __init__(self, session_factory, plan_id):
        self.session_factory = session_factory
        self.plan_id = plan_id
        self.calls = 0
        self.committed_updated_at = None

    async def search(self, spec):
        self.calls += 1
        async with self.session_factory() as session:
            plan = await session.get(PlanVersion, self.plan_id)
            assert plan is not None
            plan.pilot_json = {"success": True, "marker": "concurrent"}
            await session.commit()
            self.committed_updated_at = plan.updated_at
        return SearchPage(papers=[source_paper(1)], next_cursor=None)


def plan_draft() -> PlanDraft:
    return PlanDraft(
        topic="Agent memory",
        summary="memory",
        concepts=["agent memory"],
        sources=["openalex"],
        time_range=PlanTimeRange(from_=date(2024, 1, 1), to=None),
        source_queries=[SourceQuery(source="openalex", query="agent memory")],
        inclusion_rules=["memory"],
        exclusion_rules=["not paper"],
        field_schema=[FieldSpec(key="memory_type", label="Memory type", type="string")],
        estimated_yield={"candidates_per_month": 1},
    )


def draft_body() -> dict:
    return plan_draft().model_dump(mode="json", by_alias=True)


def make_services(gateway, connectors) -> Services:
    return Services(
        settings=Settings(_env_file=None, deepseek_api_key="test"),
        gateway=gateway,
        connectors=connectors,
    )


def make_app(services: Services, session):
    app = create_app(services=services)
    app.dependency_overrides[get_session] = SessionOverride(session)
    return app


async def make_watch(
    session,
    *,
    status: str = WatchStatus.DRAFT.value,
    sources: list[str] | None = None,
) -> Watch:
    watch = Watch(
        name="Agent memory",
        question="How do agents remember?",
        description="",
        sources=sources or ["openalex"],
        time_range={"from": "2024-01-01", "to": None},
        schedule_json={},
        budget_json={},
        status=status,
    )
    session.add(watch)
    await session.commit()
    await session.refresh(watch)
    return watch


async def make_plan(
    session,
    watch: Watch,
    *,
    version: int = 1,
    status: str = PlanStatus.VALIDATED.value,
    validation: dict | None = None,
    pilot: dict | None = None,
    plan_json: dict | None = None,
) -> PlanVersion:
    plan = PlanVersion(
        watch_id=watch.id,
        version=version,
        status=status,
        plan_json=plan_json if plan_json is not None else draft_body(),
        validation_json=(
            validation
            if validation is not None
            else {"valid": True, "errors": [], "warnings": []}
        ),
        pilot_json=pilot or {},
        impact_preview_json={},
    )
    session.add(plan)
    await session.commit()
    await session.refresh(plan)
    return plan


@pytest.mark.asyncio
async def test_build_services_uses_configured_connector_factories():
    settings = Settings(
        _env_file=None,
        deepseek_api_key="test-key",
        openalex_api_key="openalex-key",
        openalex_base_url="https://openalex.test",
        arxiv_base_url="https://arxiv.test/api/query",
        arxiv_user_agent="ResearchFlowTest/1.0",
    )

    services = build_services(settings)
    try:
        openalex = services.connectors["openalex"]
        arxiv = services.connectors["arxiv"]
        assert isinstance(openalex, OpenAlexConnector)
        assert isinstance(arxiv, ArxivConnector)
        assert openalex.base_url == "https://openalex.test"
        assert openalex.api_key == "openalex-key"
        assert openalex.capabilities.supports_cursor is True
        assert arxiv.base_url == "https://arxiv.test/api/query"
        assert arxiv.user_agent == "ResearchFlowTest/1.0"
        assert openalex.client is arxiv.client
        assert isinstance(services.gateway, DeepSeekGateway)
        assert services.settings is settings
    finally:
        await services.connectors["openalex"].client.aclose()
        await services.gateway.client.aclose()


@pytest.mark.asyncio
async def test_lifespan_uses_injected_database_url_and_still_serves_health(monkeypatch):
    calls: list[tuple[str, str | None]] = []

    def fake_init_db(url: str) -> None:
        calls.append(("init", url))

    async def fake_dispose_db() -> None:
        calls.append(("dispose", None))

    monkeypatch.setattr("researchflow.main.init_db", fake_init_db)
    monkeypatch.setattr("researchflow.main.dispose_db", fake_dispose_db)

    settings = Settings(
        _env_file=None,
        database_url="postgresql+asyncpg://injected@localhost:5432/injected_db",
    )
    services = Services(settings=settings, gateway=NeverCalledGateway(), connectors={})
    app = create_app(services=services)

    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert calls == [("init", settings.database_url), ("dispose", None)]


@pytest.mark.asyncio
async def test_watch_plan_pilot_and_approve(db_session, db_factory):
    services = make_services(ScriptedGateway(plan_draft()), {"openalex": FakeConnector()})
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/api/v1/watches",
            json={
                "name": "Agent memory",
                "question": "How do agents remember?",
                "sources": ["openalex"],
                "time_range": {"from": "2024-01-01", "to": None},
            },
        )
        assert created.status_code == 201
        watch_id = created.json()["id"]

        requested = await client.post(f"/api/v1/watches/{watch_id}/plans")
        assert requested.status_code == 202
        plan_version = requested.json()["plan_version"]
        assert plan_version == 1

        handlers = build_handlers(services)
        assert await run_available_once(db_factory, handlers, worker_id="test")
        db_session.expire_all()

        detail = await client.get(f"/api/v1/watches/{watch_id}/plans/1")
        assert detail.status_code == 200
        assert detail.json()["status"] == "VALIDATED"
        assert detail.json()["validation"]["valid"] is True

        piloted = await client.post(f"/api/v1/watches/{watch_id}/plans/1/pilot")
        assert piloted.status_code == 202
        assert await run_available_once(db_factory, handlers, worker_id="test")
        db_session.expire_all()

        after_pilot = await client.get(f"/api/v1/watches/{watch_id}/plans/1")
        pilot_json = after_pilot.json()["pilot"]
        assert pilot_json["success"] is True
        assert pilot_json["unique_candidates"] == 1
        assert pilot_json["estimated_screening_calls"] == 1
        assert pilot_json["estimated_screening_minutes"] == 1
        assert pilot_json["estimated_screening_usd"] > 0
        watch = await db_session.get(Watch, uuid.UUID(watch_id))
        await db_session.refresh(watch)
        assert watch.status == "PILOT_READY"

        approved = await client.post(
            f"/api/v1/watches/{watch_id}/plans/1/approve", json={}
        )
        assert approved.status_code == 200
        assert approved.json()["status"] == "ACTIVE"
        await db_session.refresh(watch)
        assert watch.status == "ACTIVE"
        assert watch.active_plan_version_id is not None
        assert watch.active_schema_version_id is not None

        schema = await db_session.get(SchemaVersion, watch.active_schema_version_id)
        assert schema is not None
        assert schema.version == 1
        assert schema.status == "ACTIVE"
        assert schema.fields_json == draft_body()["field_schema"]

        stale_edit = await client.patch(
            f"/api/v1/watches/{watch_id}/plans/1", json=draft_body()
        )
        assert stale_edit.status_code == 409
        assert stale_edit.json()["code"] == "ACTIVE_PLAN_CANNOT_BE_EDITED"


@pytest.mark.asyncio
async def test_request_plan_for_unknown_watch_returns_404(db_session):
    gateway = ScriptedGateway(plan_draft())
    connector = FakeConnector()
    services = make_services(gateway, {"openalex": connector})
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(f"/api/v1/watches/{uuid.uuid4()}/plans")

    assert response.status_code == 404
    assert response.json()["code"] == "WATCH_NOT_FOUND"
    assert gateway.calls == 0
    assert connector.calls == 0
    job_count = await db_session.scalar(select(func.count()).select_from(Job))
    assert job_count == 0


@pytest.mark.asyncio
async def test_patch_stale_plan_version_returns_409(db_session):
    watch = await make_watch(db_session)
    await make_plan(db_session, watch, version=1)
    await make_plan(db_session, watch, version=2, status=PlanStatus.DRAFT.value)

    services = make_services(ScriptedGateway(plan_draft()), {"openalex": FakeConnector()})
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.patch(
            f"/api/v1/watches/{watch.id}/plans/1", json=draft_body()
        )

    assert response.status_code == 409
    assert response.json()["code"] == "PLAN_VERSION_STALE"
    plan_count = await db_session.scalar(select(func.count()).select_from(PlanVersion))
    assert plan_count == 2


@pytest.mark.asyncio
async def test_archived_watch_rejects_pilot_before_connector_call(
    db_session, db_factory
):
    watch = await make_watch(db_session)
    plan = await make_plan(db_session, watch)
    watch.status = WatchStatus.ARCHIVED.value
    await db_session.commit()

    connector = FakeConnector()
    services = make_services(ScriptedGateway(plan_draft()), {"openalex": connector})
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(f"/api/v1/watches/{watch.id}/plans/1/pilot")

    assert response.status_code == 409
    assert response.json()["code"] == "WATCH_ARCHIVED"
    assert connector.calls == 0
    pilot_jobs = await db_session.scalar(
        select(func.count()).select_from(Job).where(Job.kind == "pilot_plan")
    )
    assert pilot_jobs == 0

    async with db_factory() as session:
        with pytest.raises(PilotError) as exc:
            await run_pilot(session, plan.id, {"openalex": connector})
        assert exc.value.code == "WATCH_ARCHIVED"
    assert connector.calls == 0

    async with db_factory() as session:
        stored = await session.get(PlanVersion, plan.id)
        assert stored is not None
        assert stored.status == PlanStatus.VALIDATED.value
        assert stored.pilot_json == {}


@pytest.mark.asyncio
async def test_archived_watch_rejects_approval_without_mutation(db_session, db_factory):
    watch = await make_watch(db_session)
    plan = await make_plan(db_session, watch, pilot={"success": True})
    watch.status = WatchStatus.ARCHIVED.value
    await db_session.commit()

    services = make_services(
        ScriptedGateway(plan_draft()), {"openalex": FakeConnector()}
    )
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            f"/api/v1/watches/{watch.id}/plans/1/approve", json={}
        )

    assert response.status_code == 409
    assert response.json()["code"] == "WATCH_ARCHIVED"

    async with db_factory() as session:
        stored_watch = await session.get(Watch, watch.id)
        stored_plan = await session.get(PlanVersion, plan.id)
        assert stored_watch is not None
        assert stored_plan is not None
        with pytest.raises(ApprovalError) as exc:
            await activate_plan(session, stored_watch, stored_plan)
        assert exc.value.code == "WATCH_ARCHIVED"

    async with db_factory() as session:
        stored_plan = await session.get(PlanVersion, plan.id)
        stored_watch = await session.get(Watch, watch.id)
        schema_count = await session.scalar(select(func.count()).select_from(SchemaVersion))
        assert schema_count == 0
        assert stored_plan is not None
        assert stored_plan.status == PlanStatus.VALIDATED.value
        assert stored_plan.approved_at is None
        assert stored_watch is not None
        assert stored_watch.status == WatchStatus.ARCHIVED.value
        assert stored_watch.active_plan_version_id is None
        assert stored_watch.active_schema_version_id is None


@pytest.mark.asyncio
async def test_reapproval_supersedes_previous_plan_and_schema(db_session):
    watch = await make_watch(db_session)
    first = await make_plan(db_session, watch, version=1, pilot={"success": True})
    services = make_services(
        ScriptedGateway(plan_draft()), {"openalex": FakeConnector()}
    )
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        first_approval = await client.post(
            f"/api/v1/watches/{watch.id}/plans/1/approve", json={}
        )
        assert first_approval.status_code == 200
        assert first_approval.json()["schema_version"] == 1

        second = await make_plan(db_session, watch, version=2, pilot={"success": True})
        second_approval = await client.post(
            f"/api/v1/watches/{watch.id}/plans/2/approve", json={}
        )
        assert second_approval.status_code == 200
        assert second_approval.json()["schema_version"] == 2

    await db_session.refresh(watch)
    await db_session.refresh(first)
    await db_session.refresh(second)
    schemas = list(
        await db_session.scalars(
            select(SchemaVersion)
            .where(SchemaVersion.watch_id == watch.id)
            .order_by(SchemaVersion.version)
        )
    )
    assert [schema.version for schema in schemas] == [1, 2]
    assert [schema.status for schema in schemas] == ["SUPERSEDED", "ACTIVE"]
    assert first.status == PlanStatus.SUPERSEDED.value
    assert second.status == PlanStatus.ACTIVE.value
    assert watch.status == WatchStatus.ACTIVE.value
    assert watch.active_plan_version_id == second.id
    assert watch.active_schema_version_id == schemas[1].id


@pytest.mark.asyncio
async def test_approve_requires_validated_plan_and_successful_pilot(db_session):
    no_pilot_watch = await make_watch(db_session)
    no_pilot_watch_id = no_pilot_watch.id
    await make_plan(db_session, no_pilot_watch)
    invalid_watch = await make_watch(db_session, sources=["openalex"])
    invalid_watch_id = invalid_watch.id
    await make_plan(
        db_session,
        invalid_watch,
        status=PlanStatus.DRAFT.value,
        validation={"valid": False, "errors": ["bad"], "warnings": []},
        pilot={"success": True},
    )

    services = make_services(
        ScriptedGateway(plan_draft()), {"openalex": FakeConnector()}
    )
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        missing_pilot = await client.post(
            f"/api/v1/watches/{no_pilot_watch_id}/plans/1/approve", json={}
        )
        not_validated = await client.post(
            f"/api/v1/watches/{invalid_watch_id}/plans/1/approve", json={}
        )

    assert missing_pilot.status_code == 409
    assert missing_pilot.json()["code"] == "PILOT_REQUIRED"
    assert not_validated.status_code == 409
    assert not_validated.json()["code"] == "PLAN_NOT_VALIDATED"
    schema_count = await db_session.scalar(select(func.count()).select_from(SchemaVersion))
    assert schema_count == 0


@pytest.mark.asyncio
async def test_pilot_rejects_active_and_stale_plans_without_calls_or_mutation(
    db_session, db_factory
):
    active_watch = await make_watch(db_session, status=WatchStatus.ACTIVE.value)
    active_plan = await make_plan(
        db_session, active_watch, status=PlanStatus.ACTIVE.value
    )
    stale_watch = await make_watch(db_session)
    stale_plan = await make_plan(db_session, stale_watch, version=1)
    await make_plan(db_session, stale_watch, version=2, status=PlanStatus.DRAFT.value)

    connector = FakeConnector()
    async with db_factory() as session:
        with pytest.raises(PilotError) as exc:
            await run_pilot(session, active_plan.id, {"openalex": connector})
        assert exc.value.code == "PLAN_NOT_VALIDATED"
    async with db_factory() as session:
        with pytest.raises(PilotError) as exc:
            await run_pilot(session, stale_plan.id, {"openalex": connector})
        assert exc.value.code == "PLAN_VERSION_STALE"

    assert connector.calls == 0
    async with db_factory() as session:
        stored_active = await session.get(PlanVersion, active_plan.id)
        stored_stale = await session.get(PlanVersion, stale_plan.id)
        stored_watch = await session.get(Watch, stale_watch.id)
        assert stored_active is not None
        assert stored_active.pilot_json == {}
        assert stored_active.status == PlanStatus.ACTIVE.value
        assert stored_stale is not None
        assert stored_stale.pilot_json == {}
        assert stored_stale.status == PlanStatus.VALIDATED.value
        assert stored_watch is not None
        assert stored_watch.status == WatchStatus.DRAFT.value


@pytest.mark.asyncio
async def test_api_pilot_rejects_active_stale_and_completed_plans(db_session):
    active_watch = await make_watch(db_session, status=WatchStatus.ACTIVE.value)
    await make_plan(db_session, active_watch, status=PlanStatus.ACTIVE.value)
    stale_watch = await make_watch(db_session)
    await make_plan(db_session, stale_watch, version=1)
    await make_plan(db_session, stale_watch, version=2, status=PlanStatus.DRAFT.value)
    completed_watch = await make_watch(db_session)
    await make_plan(db_session, completed_watch, pilot={"success": True})

    services = make_services(
        ScriptedGateway(plan_draft()), {"openalex": FakeConnector()}
    )
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        active = await client.post(
            f"/api/v1/watches/{active_watch.id}/plans/1/pilot"
        )
        stale = await client.post(
            f"/api/v1/watches/{stale_watch.id}/plans/1/pilot"
        )
        completed = await client.post(
            f"/api/v1/watches/{completed_watch.id}/plans/1/pilot"
        )

    assert active.status_code == 409
    assert active.json()["code"] == "PLAN_NOT_VALIDATED"
    assert stale.status_code == 409
    assert stale.json()["code"] == "PLAN_VERSION_STALE"
    assert completed.status_code == 409
    assert completed.json()["code"] == "PILOT_ALREADY_COMPLETED"
    pilot_jobs = await db_session.scalar(
        select(func.count()).select_from(Job).where(Job.kind == "pilot_plan")
    )
    assert pilot_jobs == 0


@pytest.mark.asyncio
async def test_successful_pilot_writes_no_official_data(db_session, db_factory):
    watch = await make_watch(db_session)
    plan = await make_plan(db_session, watch)

    async def official_counts(session):
        return (
            await session.scalar(select(func.count()).select_from(Paper)),
            await session.scalar(select(func.count()).select_from(WatchPaper)),
            await session.scalar(select(func.count()).select_from(Run)),
        )

    async with db_factory() as session:
        before = await official_counts(session)
    async with db_factory() as session:
        result = await run_pilot(session, plan.id, {"openalex": FakeConnector()})
        assert result.pilot_json["success"] is True
        assert result.pilot_json["unique_candidates"] == 1
    async with db_factory() as session:
        after = await official_counts(session)
        stored_watch = await session.get(Watch, watch.id)
        assert after == before
        assert after == (0, 0, 0)
        assert stored_watch is not None
        assert stored_watch.status == WatchStatus.PILOT_READY.value


@pytest.mark.asyncio
async def test_zero_result_pilot_keeps_watch_draft_and_blocks_approval(
    db_session, db_factory
):
    watch = await make_watch(db_session)
    watch_id = watch.id
    plan = await make_plan(db_session, watch)
    connector = EmptyConnector()

    async with db_factory() as session:
        result = await run_pilot(session, plan.id, {"openalex": connector})
        assert result.pilot_json["success"] is False
        assert result.pilot_json["unique_candidates"] == 0

    async with db_factory() as session:
        stored_watch = await session.get(Watch, watch_id)
        assert stored_watch is not None
        assert stored_watch.status == WatchStatus.DRAFT.value

    db_session.expire_all()
    services = make_services(
        ScriptedGateway(plan_draft()), {"openalex": EmptyConnector()}
    )
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        approved = await client.post(
            f"/api/v1/watches/{watch_id}/plans/1/approve", json={}
        )

    assert approved.status_code == 409
    assert approved.json()["code"] == "PILOT_REQUIRED"
    schema_count = await db_session.scalar(
        select(func.count()).select_from(SchemaVersion)
    )
    assert schema_count == 0


@pytest.mark.asyncio
async def test_repeated_pilot_is_a_noop_after_success(db_session, db_factory):
    watch = await make_watch(db_session)
    plan = await make_plan(db_session, watch)
    async with db_factory() as session:
        first = await run_pilot(session, plan.id, {"openalex": FakeConnector()})
        assert first.pilot_json["success"] is True
        original_pilot = dict(first.pilot_json)

    empty = EmptyConnector()
    async with db_factory() as session:
        repeated = await run_pilot(session, plan.id, {"openalex": empty})
        assert repeated.pilot_json == original_pilot

    assert empty.calls == 0
    async with db_factory() as session:
        stored_plan = await session.get(PlanVersion, plan.id)
        stored_watch = await session.get(Watch, watch.id)
        assert stored_plan is not None
        assert stored_plan.pilot_json == original_pilot
        assert stored_watch is not None
        assert stored_watch.status == WatchStatus.PILOT_READY.value


@pytest.mark.asyncio
async def test_archive_during_pilot_does_not_write_or_revive_watch(
    db_session, db_factory
):
    watch = await make_watch(db_session)
    plan = await make_plan(db_session, watch)
    connector = ArchivingConnector(db_factory, watch.id)

    async with db_factory() as session:
        with pytest.raises(PilotError) as exc:
            await run_pilot(session, plan.id, {"openalex": connector})
        assert exc.value.code == "WATCH_ARCHIVED"

    assert connector.calls == 1
    async with db_factory() as session:
        stored_plan = await session.get(PlanVersion, plan.id)
        stored_watch = await session.get(Watch, watch.id)
        assert stored_plan is not None
        assert stored_plan.pilot_json == {}
        assert stored_watch is not None
        assert stored_watch.status == WatchStatus.ARCHIVED.value


@pytest.mark.asyncio
async def test_archive_during_approval_creates_no_schema(db_session, db_factory):
    watch = await make_watch(db_session)
    plan = await make_plan(db_session, watch, pilot={"success": True})

    async with db_factory() as session:
        stale_watch = await session.get(Watch, watch.id)
        stale_plan = await session.get(PlanVersion, plan.id)
        assert stale_watch is not None
        assert stale_plan is not None
        async with db_factory() as other:
            archived = await other.get(Watch, watch.id)
            assert archived is not None
            archived.status = WatchStatus.ARCHIVED.value
            await other.commit()
        with pytest.raises(ApprovalError) as exc:
            await activate_plan(session, stale_watch, stale_plan)
        assert exc.value.code == "WATCH_ARCHIVED"

    async with db_factory() as session:
        stored_watch = await session.get(Watch, watch.id)
        stored_plan = await session.get(PlanVersion, plan.id)
        schema_count = await session.scalar(
            select(func.count()).select_from(SchemaVersion)
        )
        assert schema_count == 0
        assert stored_watch is not None
        assert stored_watch.status == WatchStatus.ARCHIVED.value
        assert stored_watch.active_plan_version_id is None
        assert stored_watch.active_schema_version_id is None
        assert stored_plan is not None
        assert stored_plan.status == PlanStatus.VALIDATED.value
        assert stored_plan.approved_at is None


@pytest.mark.asyncio
async def test_duplicate_api_pilot_requests_reuse_pending_job(db_session):
    watch = await make_watch(db_session)
    await make_plan(db_session, watch)
    services = make_services(
        ScriptedGateway(plan_draft()), {"openalex": FakeConnector()}
    )
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        first = await client.post(f"/api/v1/watches/{watch.id}/plans/1/pilot")
        second = await client.post(f"/api/v1/watches/{watch.id}/plans/1/pilot")

    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["job_id"] == second.json()["job_id"]
    pilot_jobs = await db_session.scalar(
        select(func.count()).select_from(Job).where(Job.kind == "pilot_plan")
    )
    assert pilot_jobs == 1


@pytest.mark.asyncio
async def test_impact_preview_required_maps_to_409(db_session, monkeypatch):
    watch = await make_watch(db_session)
    await make_plan(db_session, watch, pilot={"success": True})

    async def fake_activate(session, watch, plan, **kwargs):
        raise ApprovalError("IMPACT_PREVIEW_REQUIRED")

    monkeypatch.setattr("researchflow.api.plans.activate_plan", fake_activate)
    services = make_services(
        ScriptedGateway(plan_draft()), {"openalex": FakeConnector()}
    )
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            f"/api/v1/watches/{watch.id}/plans/1/approve", json={}
        )

    assert response.status_code == 409
    assert response.json()["code"] == "IMPACT_PREVIEW_REQUIRED"
    schema_count = await db_session.scalar(
        select(func.count()).select_from(SchemaVersion)
    )
    assert schema_count == 0


@pytest.mark.asyncio
async def test_missing_watch_or_plan_returns_404(db_session):
    watch = await make_watch(db_session)
    # Corrected rejection paths roll back the request session, which expires
    # ORM instances in the shared test session; capture the id up front.
    watch_id = watch.id
    unknown = uuid.uuid4()
    services = make_services(
        ScriptedGateway(plan_draft()), {"openalex": FakeConnector()}
    )
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        missing_watch = [
            await client.get(f"/api/v1/watches/{unknown}/plans/1"),
            await client.patch(
                f"/api/v1/watches/{unknown}/plans/1", json=draft_body()
            ),
            await client.post(f"/api/v1/watches/{unknown}/plans/1/pilot"),
            await client.post(
                f"/api/v1/watches/{unknown}/plans/1/approve", json={}
            ),
        ]
        missing_plan = [
            await client.get(f"/api/v1/watches/{watch_id}/plans/99"),
            await client.patch(
                f"/api/v1/watches/{watch_id}/plans/99", json=draft_body()
            ),
            await client.post(f"/api/v1/watches/{watch_id}/plans/99/pilot"),
            await client.post(
                f"/api/v1/watches/{watch_id}/plans/99/approve", json={}
            ),
        ]

    assert [response.status_code for response in missing_watch] == [404, 404, 404, 404]
    assert [response.status_code for response in missing_plan] == [404, 404, 404, 404]
    job_count = await db_session.scalar(select(func.count()).select_from(Job))
    assert job_count == 0


@pytest.mark.asyncio
async def test_plan_replacement_demotes_pilot_ready_watch(db_session, db_factory):
    watch = await make_watch(db_session)
    plan = await make_plan(db_session, watch)
    async with db_factory() as session:
        await run_pilot(session, plan.id, {"openalex": FakeConnector()})

    await db_session.refresh(watch)
    assert watch.status == WatchStatus.PILOT_READY.value

    new_plan = await create_plan_request(db_session, watch.id)

    await db_session.refresh(watch)
    await db_session.refresh(plan)
    assert watch.status == WatchStatus.DRAFT.value
    assert new_plan.version == 2
    assert plan.status == PlanStatus.SUPERSEDED.value


@pytest.mark.asyncio
async def test_edit_demotes_pilot_ready_watch(db_session):
    watch = await make_watch(db_session)
    await make_plan(db_session, watch, pilot={"success": True})
    watch.status = WatchStatus.PILOT_READY.value
    await db_session.commit()

    new_plan = await edit_plan(db_session, watch.id, 1, plan_draft())

    await db_session.refresh(watch)
    assert watch.status == WatchStatus.DRAFT.value
    assert new_plan.version == 2
    assert new_plan.pilot_json == {}


@pytest.mark.asyncio
async def test_plan_replacement_and_edit_preserve_active_watch(db_session):
    watch = await make_watch(db_session, status=WatchStatus.ACTIVE.value)
    await make_plan(db_session, watch, pilot={"success": True})

    new_plan = await create_plan_request(db_session, watch.id)
    await db_session.refresh(watch)
    assert watch.status == WatchStatus.ACTIVE.value
    assert new_plan.version == 2

    edited = await edit_plan(db_session, watch.id, new_plan.version, plan_draft())
    await db_session.refresh(watch)
    assert watch.status == WatchStatus.ACTIVE.value
    assert edited.version == 3


@pytest.mark.asyncio
async def test_approval_preserves_paused_watch(db_session):
    watch = await make_watch(db_session, status=WatchStatus.PAUSED.value)
    plan = await make_plan(db_session, watch, pilot={"success": True})

    schema = await activate_plan(db_session, watch, plan)

    await db_session.refresh(watch)
    await db_session.refresh(plan)
    assert schema.version == 1
    assert schema.status == "ACTIVE"
    assert watch.status == WatchStatus.PAUSED.value
    assert watch.active_plan_version_id == plan.id
    assert watch.active_schema_version_id == schema.id
    assert plan.status == PlanStatus.ACTIVE.value


@pytest.mark.asyncio
async def test_pilot_caps_over_returning_connector_to_one_page(db_session, db_factory):
    watch = await make_watch(db_session)
    plan = await make_plan(db_session, watch)
    connector = OverReturningConnector(count=30)

    async with db_factory() as session:
        result = await run_pilot(session, plan.id, {"openalex": connector})

    assert connector.calls == 1
    assert result.pilot_json["unique_candidates"] == 25
    assert result.pilot_json["sources"]["openalex"] == {
        "status": "SUCCEEDED",
        "records": 25,
    }
    assert len(result.pilot_json["samples"]) == 20
    assert result.pilot_json["estimated_screening_calls"] == 3


@pytest.mark.asyncio
async def test_pilot_rejects_stored_plan_with_duplicate_source_queries(
    db_session, db_factory
):
    stored_plan = draft_body()
    stored_plan["source_queries"] = [
        SourceQuery(source="openalex", query="agent memory").model_dump(),
        SourceQuery(source="openalex", query="agent memory OR recall").model_dump(),
    ]
    watch = await make_watch(db_session)
    plan = await make_plan(db_session, watch, plan_json=stored_plan)
    connector = FakeConnector()

    async with db_factory() as session:
        with pytest.raises(PilotError) as exc:
            await run_pilot(session, plan.id, {"openalex": connector})
        assert exc.value.code == "PLAN_INVALID"

    assert connector.calls == 0
    async with db_factory() as session:
        stored = await session.get(PlanVersion, plan.id)
        assert stored is not None
        assert stored.pilot_json == {}
        assert stored.status == PlanStatus.VALIDATED.value


@pytest.mark.asyncio
async def test_create_plan_rejects_watch_archived_after_stale_read(
    db_session, db_factory
):
    watch = await make_watch(db_session, status=WatchStatus.PILOT_READY.value)
    watch_id = watch.id
    await make_plan(db_session, watch, pilot={"success": True})
    stale_watch = await db_session.get(Watch, watch_id)
    assert stale_watch is not None
    assert stale_watch.status == WatchStatus.PILOT_READY.value

    async with db_factory() as other:
        archived = await other.get(Watch, watch_id)
        assert archived is not None
        archived.status = WatchStatus.ARCHIVED.value
        await other.commit()

    with pytest.raises(PlanError) as exc:
        await create_plan_request(db_session, watch_id)
    assert exc.value.code == "WATCH_ARCHIVED"

    async with db_factory() as session:
        stored_watch = await session.get(Watch, watch_id)
        plans = list(
            await session.scalars(
                select(PlanVersion).where(PlanVersion.watch_id == watch_id)
            )
        )
        assert stored_watch is not None
        assert stored_watch.status == WatchStatus.ARCHIVED.value
        assert [(plan.version, plan.status) for plan in plans] == [
            (1, PlanStatus.VALIDATED.value)
        ]


@pytest.mark.asyncio
async def test_edit_plan_rejects_watch_archived_after_stale_read(
    db_session, db_factory
):
    watch = await make_watch(db_session, status=WatchStatus.PILOT_READY.value)
    watch_id = watch.id
    plan = await make_plan(db_session, watch, pilot={"success": True})
    plan_id = plan.id
    stale_watch = await db_session.get(Watch, watch_id)
    assert stale_watch is not None
    assert stale_watch.status == WatchStatus.PILOT_READY.value

    async with db_factory() as other:
        archived = await other.get(Watch, watch_id)
        assert archived is not None
        archived.status = WatchStatus.ARCHIVED.value
        await other.commit()

    with pytest.raises(PlanError) as exc:
        await edit_plan(db_session, watch_id, 1, plan_draft())
    assert exc.value.code == "WATCH_ARCHIVED"

    async with db_factory() as session:
        stored_watch = await session.get(Watch, watch_id)
        stored_plan = await session.get(PlanVersion, plan_id)
        plan_count = await session.scalar(select(func.count()).select_from(PlanVersion))
        assert stored_watch is not None
        assert stored_watch.status == WatchStatus.ARCHIVED.value
        assert stored_plan is not None
        assert stored_plan.status == PlanStatus.VALIDATED.value
        assert stored_plan.pilot_json["success"] is True
        assert plan_count == 1


@pytest.mark.asyncio
async def test_plan_replacement_preserves_concurrent_approval(db_session, db_factory):
    watch = await make_watch(db_session, status=WatchStatus.PILOT_READY.value)
    watch_id = watch.id
    approved_plan = await make_plan(db_session, watch, pilot={"success": True})
    plan_id = approved_plan.id
    stale_watch = await db_session.get(Watch, watch_id)
    stale_plan = await db_session.get(PlanVersion, plan_id)
    assert stale_watch is not None
    assert stale_watch.status == WatchStatus.PILOT_READY.value
    assert stale_plan is not None
    assert stale_plan.status == PlanStatus.VALIDATED.value

    async with db_factory() as other:
        other_watch = await other.get(Watch, watch_id)
        other_plan = await other.get(PlanVersion, plan_id)
        assert other_watch is not None
        assert other_plan is not None
        await activate_plan(other, other_watch, other_plan)

    new_plan = await create_plan_request(db_session, watch_id)

    assert new_plan.version == 2
    assert new_plan.status == PlanStatus.DRAFT.value
    async with db_factory() as session:
        stored_watch = await session.get(Watch, watch_id)
        old_plan = await session.get(PlanVersion, plan_id)
        latest_plan = await session.get(PlanVersion, new_plan.id)
        schemas = list(
            await session.scalars(
                select(SchemaVersion).where(SchemaVersion.watch_id == watch_id)
            )
        )
        assert stored_watch is not None
        assert stored_watch.status == WatchStatus.ACTIVE.value
        assert stored_watch.active_plan_version_id == plan_id
        assert stored_watch.active_schema_version_id is not None
        assert old_plan is not None
        assert old_plan.status == PlanStatus.ACTIVE.value
        assert latest_plan is not None
        assert latest_plan.status == PlanStatus.DRAFT.value
        assert [schema.status for schema in schemas] == [SchemaStatus.ACTIVE.value]


@pytest.mark.asyncio
async def test_approval_of_superseded_plan_returns_409_without_schema(
    db_session, db_factory
):
    watch = await make_watch(db_session, status=WatchStatus.PILOT_READY.value)
    watch_id = watch.id
    old_plan = await make_plan(db_session, watch, pilot={"success": True})
    old_plan_id = old_plan.id
    new_plan = await create_plan_request(db_session, watch_id)
    assert new_plan.version == 2

    services = make_services(
        ScriptedGateway(plan_draft()), {"openalex": FakeConnector()}
    )
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            f"/api/v1/watches/{watch_id}/plans/1/approve", json={}
        )

    assert response.status_code == 409
    assert response.json()["code"] == "PLAN_VERSION_STALE"
    async with db_factory() as session:
        stored_watch = await session.get(Watch, watch_id)
        superseded = await session.get(PlanVersion, old_plan_id)
        schema_count = await session.scalar(
            select(func.count()).select_from(SchemaVersion)
        )
        assert schema_count == 0
        assert stored_watch is not None
        assert stored_watch.status == WatchStatus.DRAFT.value
        assert stored_watch.active_plan_version_id is None
        assert stored_watch.active_schema_version_id is None
        assert superseded is not None
        assert superseded.status == PlanStatus.SUPERSEDED.value
        assert superseded.approved_at is None


@pytest.mark.asyncio
async def test_approval_rejects_non_latest_validated_plan(db_session, db_factory):
    watch = await make_watch(db_session)
    watch_id = watch.id
    first = await make_plan(db_session, watch, version=1, pilot={"success": True})
    first_id = first.id
    second = await make_plan(db_session, watch, version=2, pilot={"success": True})
    second_id = second.id

    services = make_services(
        ScriptedGateway(plan_draft()), {"openalex": FakeConnector()}
    )
    app = make_app(services, db_session)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            f"/api/v1/watches/{watch_id}/plans/1/approve", json={}
        )

    assert response.status_code == 409
    assert response.json()["code"] == "PLAN_VERSION_STALE"
    async with db_factory() as session:
        stored_watch = await session.get(Watch, watch_id)
        stored_first = await session.get(PlanVersion, first_id)
        stored_second = await session.get(PlanVersion, second_id)
        schema_count = await session.scalar(
            select(func.count()).select_from(SchemaVersion)
        )
        assert schema_count == 0
        assert stored_watch is not None
        assert stored_watch.active_plan_version_id is None
        assert stored_watch.active_schema_version_id is None
        assert stored_first is not None
        assert stored_first.status == PlanStatus.VALIDATED.value
        assert stored_first.approved_at is None
        assert stored_second is not None
        assert stored_second.status == PlanStatus.VALIDATED.value


@pytest.mark.asyncio
async def test_pilot_noop_returns_usable_plan_when_success_committed_concurrently(
    db_session, db_factory
):
    watch = await make_watch(db_session)
    watch_id = watch.id
    plan = await make_plan(db_session, watch)
    plan_id = plan.id
    connector = ConcurrentSuccessConnector(db_factory, plan_id)

    async with db_factory() as session:
        result = await run_pilot(session, plan_id, {"openalex": connector})
        assert result.pilot_json == {"success": True, "marker": "concurrent"}
        # A rollback would expire the returned instance; this access must not
        # raise MissingGreenlet.
        assert result.version == 1

    assert connector.calls == 1
    async with db_factory() as session:
        stored_plan = await session.get(PlanVersion, plan_id)
        stored_watch = await session.get(Watch, watch_id)
        assert stored_plan is not None
        assert stored_plan.pilot_json == {"success": True, "marker": "concurrent"}
        # No rewrite happened after the concurrent success was committed.
        assert stored_plan.updated_at == connector.committed_updated_at
        assert stored_plan.status == PlanStatus.VALIDATED.value
        assert stored_watch is not None
        assert stored_watch.status == WatchStatus.DRAFT.value


async def wait_until_watch_locked(db_engine, watch_id, *, timeout: float = 5.0) -> None:
    """Block until another transaction holds a row lock on the watch."""
    deadline = asyncio.get_running_loop().time() + timeout
    async with db_engine.connect() as connection:
        while True:
            try:
                locked = await connection.execute(
                    select(Watch.id)
                    .where(Watch.id == watch_id)
                    .with_for_update(nowait=True)
                )
                assert locked.first() is not None
                # The probe won the race; release the lock and try again.
                await connection.rollback()
            except DBAPIError as exc:
                await connection.rollback()
                if getattr(exc.orig, "sqlstate", None) != "55P03":
                    raise
                return
            if asyncio.get_running_loop().time() > deadline:
                pytest.fail("the plan replacement never locked the watch row")
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "edit"])
async def test_generation_and_plan_replacement_do_not_deadlock(
    db_session, db_factory, db_engine, operation
):
    watch = await make_watch(db_session)
    watch_id = watch.id
    plan = await make_plan(
        db_session, watch, version=1, status=PlanStatus.DRAFT.value
    )
    plan_id = plan.id
    gateway = GatedGateway(plan_draft())

    # Pin each operation to its own connection so the session-level
    # deadlock_timeout below is guaranteed to apply to the transaction that
    # deadlocks. 200ms makes an unfixed implementation fail promptly.
    async with (
        db_engine.connect() as generation_connection,
        db_engine.connect() as replacement_connection,
    ):
        for connection in (generation_connection, replacement_connection):
            await connection.execute(text("SET deadlock_timeout = '200ms'"))
            await connection.commit()

        async def generate():
            async with AsyncSession(
                bind=generation_connection, expire_on_commit=False
            ) as session:
                return await generate_plan_for_version(session, plan_id, gateway)

        async def replace():
            async with AsyncSession(
                bind=replacement_connection, expire_on_commit=False
            ) as session:
                if operation == "create":
                    return await create_plan_request(session, watch_id)
                return await edit_plan(session, watch_id, 1, plan_draft())

        generation_task = asyncio.create_task(generate())
        replacement_task: asyncio.Task | None = None
        try:
            # complete_json is entered only after the plan row lock is held.
            await asyncio.wait_for(gateway.entered.wait(), timeout=5)
            replacement_task = asyncio.create_task(replace())
            # Prove the replacement holds the watch lock while it waits for
            # the generation's plan lock; otherwise both tasks could serialize
            # by accident and the test would pass without exercising the race.
            await wait_until_watch_locked(db_engine, watch_id)
            gateway.release.set()
            results = await asyncio.wait_for(
                asyncio.gather(
                    generation_task,
                    replacement_task,
                    return_exceptions=True,
                ),
                timeout=10,
            )
        finally:
            gateway.release.set()
            pending = [
                task
                for task in (generation_task, replacement_task)
                if task is not None and not task.done()
            ]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    generated, replaced = results
    assert not isinstance(generated, BaseException), f"generation failed: {generated!r}"
    assert not isinstance(replaced, BaseException), f"replacement failed: {replaced!r}"
    assert gateway.calls == 1
    assert generated.version == 1
    assert replaced.version == 2

    expected_status = (
        PlanStatus.DRAFT.value if operation == "create" else PlanStatus.VALIDATED.value
    )
    async with db_factory() as session:
        stored_watch = await session.get(Watch, watch_id)
        plans = list(
            await session.scalars(
                select(PlanVersion)
                .where(PlanVersion.watch_id == watch_id)
                .order_by(PlanVersion.version)
            )
        )
        model_calls = await session.scalar(
            select(func.count())
            .select_from(ModelCall)
            .where(ModelCall.watch_id == watch_id)
        )
        assert stored_watch is not None
        assert stored_watch.status == WatchStatus.DRAFT.value
        assert [(item.version, item.status) for item in plans] == [
            (1, PlanStatus.SUPERSEDED.value),
            (2, expected_status),
        ]
        if operation == "create":
            assert plans[1].plan_json == {}
        else:
            assert plans[1].plan_json == draft_body()
            assert plans[1].validation_json["valid"] is True
        assert model_calls == 1
