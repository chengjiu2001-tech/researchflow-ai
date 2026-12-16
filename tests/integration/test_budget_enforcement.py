from datetime import UTC, datetime
from decimal import Decimal

from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from researchflow.config import Settings
from researchflow.db import get_session
from researchflow.enums import WatchStatus
from researchflow.main import create_app
from researchflow.models import (
    Job,
    ModelCall,
    PlanVersion,
    Run,
    SchemaVersion,
    SourceCheckpoint,
    Watch,
)
from researchflow.runtime import Services
from researchflow.services.app_settings import get_or_create_app_settings
from researchflow.services.scheduling import enqueue_due_runs


class SessionOverride:
    def __init__(self, session):
        self.session = session

    async def __call__(self):
        yield self.session


class NeverCalledGateway:
    async def complete_json(self, **kwargs):
        raise AssertionError("gateway must not be called")


def make_services() -> Services:
    return Services(
        settings=Settings(_env_file=None, app_base_url="http://test"),
        gateway=NeverCalledGateway(),
        connectors={},
    )


def make_app(services, session):
    app = create_app(services=services)
    app.dependency_overrides[get_session] = SessionOverride(session)
    return app


async def seed_active_watch(session) -> Watch:
    watch = Watch(
        name="Budget",
        question="Does it fit?",
        sources=["openalex"],
        status=WatchStatus.ACTIVE.value,
        schedule_json={
            "frequency": "daily",
            "day": "SUN",
            "time": "00:00",
            "timezone": "Asia/Shanghai",
            "catch_up": True,
        },
    )
    session.add(watch)
    await session.flush()
    plan = PlanVersion(
        watch_id=watch.id,
        version=1,
        status="ACTIVE",
        plan_json={},
    )
    schema = SchemaVersion(
        watch_id=watch.id,
        version=1,
        status="ACTIVE",
        fields_json=[],
    )
    session.add_all([plan, schema])
    await session.flush()
    watch.active_plan_version_id = plan.id
    watch.active_schema_version_id = schema.id
    await session.commit()
    return watch


async def spend(session, watch, amount: str) -> None:
    session.add(
        ModelCall(
            watch_id=watch.id,
            stage="SCREENING",
            agent="screener",
            model="deepseek-flash",
            provider_model="deepseek-flash",
            cost_usd=Decimal(amount),
            prompt_version="screen.v1",
            input_hash=f"hash-{amount}",
        )
    )
    await session.commit()


async def set_cap(session, *, amount: Decimal, enabled: bool = True) -> None:
    row = await get_or_create_app_settings(session)
    row.monthly_budget_enabled = enabled
    row.monthly_budget_usd = amount
    await session.commit()


async def test_manual_run_is_blocked_and_creates_no_run_or_job(db_session):
    watch = await seed_active_watch(db_session)
    await spend(db_session, watch, "5.00")
    await set_cap(db_session, amount=Decimal("5.00"))
    services = make_services()
    app = make_app(services, db_session)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/api/v1/watches/{watch.id}/runs",
            json={"mode": "BASELINE", "budget_limit_usd": "3.00"},
        )

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "MONTHLY_BUDGET_EXHAUSTED"
    assert "设置页" in body["message"]
    assert body["budget"]["enabled"] is True
    assert body["budget"]["spent_usd"] == "5.00"
    assert body["budget"]["requested_usd"] == "3.00"
    assert await db_session.scalar(select(func.count(Run.id))) == 0
    assert await db_session.scalar(select(func.count(Job.id))) == 0


async def test_zero_budget_run_is_allowed_when_committed_exceeds_cap(db_session):
    watch = await seed_active_watch(db_session)
    await spend(db_session, watch, "5.00")
    await set_cap(db_session, amount=Decimal("5.00"))
    app = make_app(make_services(), db_session)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/api/v1/watches/{watch.id}/runs",
            json={"mode": "BASELINE", "budget_limit_usd": "0"},
        )

    assert response.status_code == 202
    assert response.json()["budget_limit_usd"] == 0.0
    run = await db_session.scalar(select(Run))
    assert run is not None
    assert run.budget_limit_usd == Decimal("0.0000")


async def test_disabled_monthly_budget_allows_run(db_session):
    watch = await seed_active_watch(db_session)
    await spend(db_session, watch, "5.00")
    await set_cap(
        db_session, amount=Decimal("1.00"), enabled=False
    )
    app = make_app(make_services(), db_session)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/api/v1/watches/{watch.id}/runs",
            json={"mode": "BASELINE", "budget_limit_usd": "3.00"},
        )

    assert response.status_code == 202
    assert await db_session.scalar(select(func.count(Run.id))) == 1


async def test_scheduled_delta_skips_when_budget_is_exhausted(
    db_session, db_factory
):
    watch = await seed_active_watch(db_session)
    plan_id = watch.active_plan_version_id
    db_session.add(
        SourceCheckpoint(
            watch_id=watch.id,
            source="openalex",
            query_hash="q",
            plan_version_id=plan_id,
            high_watermark=watch.created_at.date(),
        )
    )
    await spend(db_session, watch, "5.00")
    await set_cap(db_session, amount=Decimal("5.00"))
    await db_session.commit()
    services = make_services()

    created = await enqueue_due_runs(
        db_factory,
        services,
        now=datetime.now(UTC),
    )

    assert created == []
    assert await db_session.scalar(select(func.count(Run.id))) == 0
    assert (
        await db_session.scalar(
            select(func.count(Job.id)).where(Job.kind == "execute_baseline")
        )
        == 0
    )
