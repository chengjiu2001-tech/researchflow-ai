from decimal import Decimal

from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from researchflow.config import Settings
from researchflow.db import get_session
from researchflow.enums import WatchStatus
from researchflow.main import create_app
from researchflow.models import Job, ModelCall, PlanVersion, Watch
from researchflow.runtime import Services
from researchflow.services.app_settings import get_or_create_app_settings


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
        settings=Settings(
            _env_file=None,
            app_base_url="http://test",
            plan_generation_reserve_usd=Decimal("1.00"),
        ),
        gateway=NeverCalledGateway(),
        connectors={},
    )


async def test_plan_request_returns_409_and_writes_nothing(db_session):
    watch = Watch(
        name="Budgeted plan",
        question="Will it generate?",
        sources=["openalex"],
        status=WatchStatus.DRAFT.value,
    )
    db_session.add(watch)
    await db_session.flush()
    row = await get_or_create_app_settings(db_session)
    row.monthly_budget_usd = Decimal("1.00")
    db_session.add(
        ModelCall(
            watch_id=watch.id,
            stage="PLAN",
            agent="planner",
            model="deepseek-v4-pro",
            provider_model="deepseek-v4-pro",
            cost_usd=Decimal("1.00"),
            prompt_version="plan.v2",
            input_hash="spent",
        )
    )
    await db_session.commit()
    services = make_services()
    app = create_app(services=services)
    app.dependency_overrides[get_session] = SessionOverride(db_session)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/api/v1/watches/{watch.id}/plans")

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "MONTHLY_BUDGET_EXHAUSTED"
    assert body["budget"]["requested_usd"] == "1.00"
    assert body["budget"]["spent_usd"] == "1.00"
    assert (
        await db_session.scalar(select(func.count()).select_from(PlanVersion))
        == 0
    )
    assert (
        await db_session.scalar(
            select(func.count(Job.id)).where(Job.kind == "generate_plan")
        )
        == 0
    )
