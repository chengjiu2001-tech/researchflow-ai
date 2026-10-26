import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from researchflow.config import Settings
from researchflow.connectors.arxiv import ArxivConnector
from researchflow.connectors.base import ConnectorCapabilities, SearchPage, SourcePaper
from researchflow.connectors.openalex import OpenAlexConnector
from researchflow.db import get_session
from researchflow.enums import PlanStatus, WatchStatus
from researchflow.jobs import run_available_once
from researchflow.llm.gateway import DeepSeekGateway, LLMResult, LLMUsage
from researchflow.main import create_app
from researchflow.models import Job, PlanVersion, SchemaVersion, Watch
from researchflow.runtime import Services, build_services
from researchflow.services.compiler import FieldSpec, PlanDraft, PlanTimeRange, SourceQuery
from researchflow.services.pilot import PilotError, run_pilot
from researchflow.services.plans import ApprovalError, activate_plan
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


class NeverCalledGateway:
    async def complete_json(self, **kwargs):
        raise AssertionError("gateway must not be called")


class FakeConnector:
    name = "openalex"
    capabilities = ConnectorCapabilities(True, True, 100)

    def __init__(self):
        self.calls = 0

    async def search(self, spec):
        self.calls += 1
        return SearchPage(
            papers=[
                SourcePaper(
                    source=self.name,
                    source_record_id="W1",
                    title="Memory for agents",
                    abstract="We test memory.",
                    publication_date=date(2025, 1, 1),
                    authors=["A"],
                    doi="10.1000/one",
                    arxiv_id=None,
                    url="https://example.org/1",
                    license="cc-by",
                    oa_status="gold",
                    venue=None,
                    source_updated_at=datetime(2025, 1, 1, tzinfo=UTC),
                    raw={"id": "W1"},
                )
            ],
            next_cursor=None,
        )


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
) -> PlanVersion:
    plan = PlanVersion(
        watch_id=watch.id,
        version=version,
        status=status,
        plan_json=draft_body(),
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
    await make_plan(db_session, no_pilot_watch)
    invalid_watch = await make_watch(db_session, sources=["openalex"])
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
            f"/api/v1/watches/{no_pilot_watch.id}/plans/1/approve", json={}
        )
        not_validated = await client.post(
            f"/api/v1/watches/{invalid_watch.id}/plans/1/approve", json={}
        )

    assert missing_pilot.status_code == 409
    assert missing_pilot.json()["code"] == "PILOT_REQUIRED"
    assert not_validated.status_code == 409
    assert not_validated.json()["code"] == "PLAN_NOT_VALIDATED"
    schema_count = await db_session.scalar(select(func.count()).select_from(SchemaVersion))
    assert schema_count == 0
