from datetime import date
from decimal import Decimal

from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from researchflow.config import Settings
from researchflow.db import get_session
from researchflow.enums import JobStatus, PlanStatus, WatchStatus
from researchflow.jobs import run_available_once
from researchflow.llm.gateway import LLMResult, LLMUsage
from researchflow.llm.plan_agent import PLAN_PROMPT_VERSION
from researchflow.main import create_app
from researchflow.models import Job, ModelCall, PlanVersion, Watch
from researchflow.runtime import Services
from researchflow.services.app_settings import get_or_create_app_settings
from researchflow.services.compiler import (
    FieldSpec,
    PlanDraft,
    PlanTimeRange,
    SourceQuery,
)
from researchflow.services.worker_handlers import build_handlers

BRIEF = (
    "研究 2022 年以来智能体的长期记忆机制，重点关注评测方法、"
    "记忆更新频率和遗忘策略。"
)


class SessionOverride:
    def __init__(self, session):
        self.session = session

    async def __call__(self):
        yield self.session


class CapturingPlanGateway:
    def __init__(self, draft: PlanDraft) -> None:
        self.draft = draft
        self.calls: list[dict] = []

    async def complete_json(self, **kwargs):
        self.calls.append(kwargs)
        return LLMResult(
            content=self.draft,
            model=kwargs["model"],
            provider_model="fake-provider-model",
            usage=LLMUsage(input_tokens=100, cached_input_tokens=0, output_tokens=50),
            cost_usd=Decimal("0.000100"),
            request_id="fake-request",
            input_hash="a" * 64,
        )


def plan_draft() -> PlanDraft:
    return PlanDraft(
        topic="Agent memory",
        summary="长期记忆机制、评测与遗忘策略。",
        concepts=["agent memory", "forgetting", "evaluation"],
        sources=["openalex", "arxiv"],
        time_range=PlanTimeRange(from_=date(2022, 1, 1), to=None),
        source_queries=[
            SourceQuery(source="openalex", query="agent long-term memory evaluation"),
            SourceQuery(source="arxiv", query="all:agent long-term memory"),
        ],
        inclusion_rules=["必须研究智能体记忆"],
        exclusion_rules=["不是研究论文"],
        field_schema=[
            FieldSpec(key="memory_type", label="Memory type", type="string")
        ],
        estimated_yield={"candidates_per_month": 10},
    )


def plan_json() -> dict:
    return plan_draft().model_dump(mode="json", by_alias=True)


def make_services(gateway) -> Services:
    return Services(
        settings=Settings(
            _env_file=None,
            deepseek_api_key="test",
            plan_generation_reserve_usd=Decimal("1.00"),
        ),
        gateway=gateway,
        connectors={},
    )


def make_client(services: Services, session):
    app = create_app(services=services)
    app.dependency_overrides[get_session] = SessionOverride(session)
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    )


async def seed_watch_and_plan(session) -> tuple[Watch, PlanVersion]:
    watch = Watch(
        name="Agent memory",
        question="How do agents remember?",
        description="长期记忆的机制与评测。",
        sources=["openalex", "arxiv"],
        time_range={"from": "2022-01-01", "to": None},
        schedule_json={},
        budget_json={},
        status=WatchStatus.DRAFT.value,
    )
    session.add(watch)
    await session.flush()
    plan = PlanVersion(
        watch_id=watch.id,
        version=1,
        status=PlanStatus.VALIDATED.value,
        plan_json=plan_json(),
        validation_json={"valid": True, "errors": [], "warnings": []},
        pilot_json={},
        impact_preview_json={},
    )
    session.add(plan)
    await session.commit()
    await session.refresh(watch)
    await session.refresh(plan)
    return watch, plan


async def add_plan(
    session,
    watch: Watch,
    *,
    version: int,
    status: str = PlanStatus.DRAFT.value,
    body: dict | None = None,
) -> PlanVersion:
    plan = PlanVersion(
        watch_id=watch.id,
        version=version,
        status=status,
        plan_json=body if body is not None else {},
        validation_json={},
        pilot_json={},
        impact_preview_json={},
    )
    session.add(plan)
    await session.commit()
    await session.refresh(plan)
    return plan


async def test_ai_assist_generates_fields_and_status_polling(db_session, db_factory):
    watch, first_plan = await seed_watch_and_plan(db_session)
    gateway = CapturingPlanGateway(plan_draft())
    services = make_services(gateway)

    async with make_client(services, db_session) as client:
        page = await client.get(f"/watches/{watch.id}/plans/1/edit")
        assert page.status_code == 200
        assert "AI 辅助填写" in page.text
        assert "研究问题描述" in page.text
        assert "How do agents remember?" in page.text
        assert "AI 生成并填入" in page.text

        assisted = await client.post(
            f"/watches/{watch.id}/plans/1/assist",
            data={"research_brief": BRIEF},
        )
        assert assisted.status_code == 303
        assert f"/watches/{watch.id}/plans/2/edit" in assisted.headers["location"]

        generated_plan = await db_session.scalar(
            select(PlanVersion).where(
                PlanVersion.watch_id == watch.id,
                PlanVersion.version == 2,
            )
        )
        assert generated_plan is not None
        assert generated_plan.status == PlanStatus.DRAFT.value
        assert generated_plan.plan_json == {}
        await db_session.refresh(first_plan)
        assert first_plan.status == PlanStatus.SUPERSEDED.value

        job = await db_session.scalar(
            select(Job).where(
                Job.kind == "generate_plan",
                Job.payload["plan_version_id"].astext == str(generated_plan.id),
            )
        )
        assert job is not None
        assert job.status == JobStatus.PENDING.value
        assert job.payload["research_brief"] == BRIEF
        assert (
            await db_session.scalar(select(func.count()).select_from(ModelCall))
        ) == 0

        pending_page = await client.get(assisted.headers["location"])
        assert pending_page.status_code == 200
        assert "AI 正在生成计划" in pending_page.text
        assert BRIEF in pending_page.text
        assert "保存为新计划版本" not in pending_page.text

        pending_status = await client.get(
            f"/watches/{watch.id}/plans/2/assist-status"
        )
        assert pending_status.status_code == 200
        assert pending_status.json()["state"] == "pending"

    handlers = build_handlers(services)
    assert await run_available_once(db_factory, handlers, worker_id="test")
    db_session.expire_all()
    await db_session.refresh(watch)

    assert len(gateway.calls) == 1
    assert BRIEF in gateway.calls[0]["user"]

    async with make_client(services, db_session) as client:
        completed_status = await client.get(
            f"/watches/{watch.id}/plans/2/assist-status"
        )
        assert completed_status.status_code == 200
        assert completed_status.json()["state"] == "completed"

        completed_page = await client.get(
            f"/watches/{watch.id}/plans/2/edit"
        )
        assert completed_page.status_code == 200
        assert "AI 已根据研究问题描述填写" in completed_page.text
        assert "Agent memory" in completed_page.text
        assert "保存为新计划版本" in completed_page.text

    generated_plan = await db_session.scalar(
        select(PlanVersion).where(
            PlanVersion.watch_id == watch.id,
            PlanVersion.version == 2,
        )
    )
    assert generated_plan is not None
    assert generated_plan.status == PlanStatus.VALIDATED.value
    assert generated_plan.plan_json["topic"] == "Agent memory"

    call = await db_session.scalar(select(ModelCall))
    assert call is not None
    assert call.prompt_version == PLAN_PROMPT_VERSION
    assert call.stage == "PLAN"


async def test_ai_assist_rejects_blank_or_overlong_brief(db_session):
    watch, _ = await seed_watch_and_plan(db_session)
    gateway = CapturingPlanGateway(plan_draft())
    services = make_services(gateway)

    async with make_client(services, db_session) as client:
        blank = await client.post(
            f"/watches/{watch.id}/plans/1/assist",
            data={"research_brief": "   "},
        )
        assert blank.status_code == 422
        assert "请填写研究问题描述" in blank.text

        overlong = await client.post(
            f"/watches/{watch.id}/plans/1/assist",
            data={"research_brief": "x" * 6001},
        )
        assert overlong.status_code == 422
        assert "6000" in overlong.text

    assert (
        await db_session.scalar(select(func.count()).select_from(PlanVersion))
    ) == 1
    assert (
        await db_session.scalar(
            select(func.count(Job.id)).where(Job.kind == "generate_plan")
        )
    ) == 0
    assert gateway.calls == []


async def test_ai_assist_rejects_a_stale_plan_version(db_session):
    watch, first_plan = await seed_watch_and_plan(db_session)
    await add_plan(db_session, watch, version=2)
    first_plan.status = PlanStatus.SUPERSEDED.value
    await db_session.commit()

    gateway = CapturingPlanGateway(plan_draft())
    services = make_services(gateway)
    async with make_client(services, db_session) as client:
        response = await client.post(
            f"/watches/{watch.id}/plans/1/assist",
            data={"research_brief": BRIEF},
        )

    assert response.status_code == 303
    assert "error=plan-stale" in response.headers["location"]
    assert (
        await db_session.scalar(select(func.count()).select_from(PlanVersion))
    ) == 2
    assert (
        await db_session.scalar(
            select(func.count(Job.id)).where(Job.kind == "generate_plan")
        )
    ) == 0
    assert gateway.calls == []


async def test_ai_assist_is_blocked_by_the_monthly_budget(db_session):
    watch, plan = await seed_watch_and_plan(db_session)
    app_settings = await get_or_create_app_settings(db_session)
    app_settings.monthly_budget_enabled = True
    app_settings.monthly_budget_usd = Decimal("0.00")
    await db_session.commit()

    gateway = CapturingPlanGateway(plan_draft())
    services = make_services(gateway)
    async with make_client(services, db_session) as client:
        response = await client.post(
            f"/watches/{watch.id}/plans/1/assist",
            data={"research_brief": BRIEF},
        )

    assert response.status_code == 409
    assert "月度预算不足" in response.text
    assert (
        await db_session.scalar(select(func.count()).select_from(PlanVersion))
    ) == 1
    assert (
        await db_session.scalar(
            select(func.count(Job.id)).where(Job.kind == "generate_plan")
        )
    ) == 0
    assert gateway.calls == []


async def test_ai_assist_shows_a_failed_generation_for_retry(db_session):
    watch, first_plan = await seed_watch_and_plan(db_session)
    failed_plan = await add_plan(db_session, watch, version=2)
    failed_plan_id = failed_plan.id
    first_plan.status = PlanStatus.SUPERSEDED.value
    db_session.add(
        Job(
            kind="generate_plan",
            payload={
                "plan_version_id": str(failed_plan_id),
                "research_brief": BRIEF,
            },
            status=JobStatus.FAILED.value,
            last_error="LLMError: upstream timeout",
        )
    )
    await db_session.commit()

    services = make_services(CapturingPlanGateway(plan_draft()))
    async with make_client(services, db_session) as client:
        page = await client.get(f"/watches/{watch.id}/plans/2/edit")
        assert page.status_code == 200
        assert "AI 生成失败" in page.text
        assert "upstream timeout" in page.text
        assert "AI 生成并填入" in page.text
        assert BRIEF in page.text

        status = await client.get(
            f"/watches/{watch.id}/plans/2/assist-status"
        )
        assert status.status_code == 200
        assert status.json()["state"] == "failed"
        assert "upstream timeout" in status.json()["error"]


async def test_ai_assist_status_returns_404_for_unknown_plan(db_session):
    watch, _ = await seed_watch_and_plan(db_session)
    services = make_services(CapturingPlanGateway(plan_draft()))

    async with make_client(services, db_session) as client:
        response = await client.get(
            f"/watches/{watch.id}/plans/99/assist-status"
        )

    assert response.status_code == 404
    assert response.json()["code"] == "PLAN_NOT_FOUND"
