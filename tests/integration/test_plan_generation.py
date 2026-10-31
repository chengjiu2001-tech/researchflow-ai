from decimal import Decimal

import pytest
from sqlalchemy import func, select

from researchflow.enums import PlanStatus, WatchStatus
from researchflow.llm.gateway import LLMResult, LLMUsage, LLMValidationError
from researchflow.llm.plan_agent import (
    MAX_RESEARCH_BRIEF_CHARS,
    PLAN_PROMPT_VERSION,
    PLAN_SYSTEM,
)
from researchflow.models import Job, ModelCall, PlanVersion, Watch
from researchflow.services.compiler import (
    FieldSpec,
    PlanDraft,
    PlanTimeRange,
    SourceQuery,
)
from researchflow.services.plans import (
    PlanError,
    create_plan_request,
    edit_plan,
    generate_plan_for_version,
)


class FakePlanGateway:
    def __init__(self, draft: PlanDraft):
        self.draft = draft

    async def complete_json(self, **kwargs):
        return LLMResult(
            content=self.draft,
            model=kwargs["model"],
            provider_model="fake-provider-model",
            usage=LLMUsage(input_tokens=100, cached_input_tokens=0, output_tokens=50),
            cost_usd=Decimal("0.000100"),
            request_id="fake-request",
            input_hash="a" * 64,
        )


class CapturingPlanGateway(FakePlanGateway):
    def __init__(self, draft: PlanDraft):
        super().__init__(draft)
        self.kwargs: dict | None = None

    async def complete_json(self, **kwargs):
        self.kwargs = kwargs
        return await super().complete_json(**kwargs)


class InvalidPlanGateway:
    def __init__(self, draft: PlanDraft):
        self.draft = draft
        self.calls = 0

    async def complete_json(self, **kwargs):
        self.calls += 1
        raise LLMValidationError(
            "plan response failed schema validation",
            LLMResult(
                content=self.draft,
                model=kwargs["model"],
                provider_model="fake-provider-model",
                usage=LLMUsage(
                    input_tokens=100, cached_input_tokens=0, output_tokens=50
                ),
                cost_usd=Decimal("0.000321"),
                request_id="invalid-plan-request",
                input_hash="b" * 64,
            ),
        )


def draft() -> PlanDraft:
    return PlanDraft(
        topic="Agent memory",
        summary="memory",
        concepts=["agent memory"],
        sources=["openalex", "arxiv"],
        time_range=PlanTimeRange(from_=None, to=None),
        source_queries=[
            SourceQuery(source="openalex", query="agent memory"),
            SourceQuery(source="arxiv", query="all:agent memory"),
        ],
        inclusion_rules=["includes memory"],
        exclusion_rules=["not a paper"],
        field_schema=[FieldSpec(key="memory_type", label="Memory type", type="string")],
        estimated_yield={"candidates_per_month": 10},
    )


async def make_watch(db_session) -> Watch:
    watch = Watch(
        name="Agent memory",
        question="How do agents remember?",
        description="",
        sources=["openalex", "arxiv"],
        time_range={},
        schedule_json={},
        budget_json={},
    )
    db_session.add(watch)
    await db_session.commit()
    return watch


async def open_plan_heads(db_session, watch_id) -> list[PlanVersion]:
    return list(
        await db_session.scalars(
            select(PlanVersion).where(
                PlanVersion.watch_id == watch_id,
                PlanVersion.status.in_(
                    [PlanStatus.DRAFT.value, PlanStatus.VALIDATED.value]
                ),
            )
        )
    )


def test_plan_prompt_requires_one_query_per_source():
    assert PLAN_PROMPT_VERSION == "plan.v3"
    assert "每个允许来源必须且只能有一条" in PLAN_SYSTEM


@pytest.mark.asyncio
async def test_plan_request_generates_validated_version_and_records_usage(db_session):
    watch = await make_watch(db_session)

    plan = await create_plan_request(db_session, watch.id)
    assert plan.status == "DRAFT"
    result = await generate_plan_for_version(
        db_session, plan.id, FakePlanGateway(draft())
    )

    assert result.status == "VALIDATED"
    assert result.plan_json["topic"] == "Agent memory"
    calls = (await db_session.execute(ModelCall.__table__.select())).all()
    assert len(calls) == 1
    assert calls[0].cost_usd == Decimal("0.000100")
    assert calls[0].prompt_version == PLAN_PROMPT_VERSION


@pytest.mark.asyncio
async def test_edit_plan_creates_a_new_validated_version(db_session):
    watch = await make_watch(db_session)

    first = await create_plan_request(db_session, watch.id)
    await generate_plan_for_version(db_session, first.id, FakePlanGateway(draft()))
    edited_draft = draft().model_copy(update={"summary": "edited summary"})
    second = await edit_plan(db_session, watch.id, 1, edited_draft)

    assert second.version == 2
    assert second.status == "VALIDATED"
    assert second.plan_json["summary"] == "edited summary"
    await db_session.refresh(first)
    assert first.status == "SUPERSEDED"
    heads = await open_plan_heads(db_session, watch.id)
    assert [head.id for head in heads] == [second.id]


@pytest.mark.asyncio
async def test_generate_rejects_archived_watch_without_calling_model(db_session):
    watch = await make_watch(db_session)
    plan = await create_plan_request(db_session, watch.id)
    plan_id = plan.id
    watch.status = WatchStatus.ARCHIVED.value
    await db_session.commit()

    with pytest.raises(PlanError) as exc:
        await generate_plan_for_version(db_session, plan_id, FakePlanGateway(draft()))

    assert exc.value.code == "WATCH_ARCHIVED"
    calls = (await db_session.execute(ModelCall.__table__.select())).all()
    assert calls == []
    stored = await db_session.get(PlanVersion, plan_id)
    assert stored.status == PlanStatus.DRAFT.value
    assert stored.plan_json == {}


@pytest.mark.asyncio
async def test_edit_rejects_archived_watch(db_session):
    watch = await make_watch(db_session)
    plan = await create_plan_request(db_session, watch.id)
    watch_id = watch.id
    watch.status = WatchStatus.ARCHIVED.value
    await db_session.commit()

    with pytest.raises(PlanError) as exc:
        await edit_plan(db_session, watch_id, plan.version, draft())

    assert exc.value.code == "WATCH_ARCHIVED"
    heads = await open_plan_heads(db_session, watch_id)
    assert [head.version for head in heads] == [plan.version]


@pytest.mark.asyncio
async def test_edit_rejects_stale_non_latest_version(db_session):
    watch = await make_watch(db_session)
    watch_id = watch.id
    first = await create_plan_request(db_session, watch_id)
    await generate_plan_for_version(db_session, first.id, FakePlanGateway(draft()))
    second = await create_plan_request(db_session, watch_id)
    second_version = second.version

    with pytest.raises(PlanError) as exc:
        # Stale-edit rejection now rolls back the request transaction, which
        # expires the shared test-session instances; ids were captured above.
        await edit_plan(db_session, watch_id, first.version, draft())

    assert exc.value.code == "PLAN_VERSION_STALE"
    heads = await open_plan_heads(db_session, watch_id)
    assert [head.version for head in heads] == [second_version]


@pytest.mark.asyncio
async def test_edit_supersedes_every_other_open_version(db_session):
    watch = await make_watch(db_session)
    first = await create_plan_request(db_session, watch.id)
    await generate_plan_for_version(db_session, first.id, FakePlanGateway(draft()))
    second = await create_plan_request(db_session, watch.id)
    # Simulate the fork the stale-edit guard now prevents: two validated heads.
    first.status = PlanStatus.VALIDATED.value
    second.status = PlanStatus.VALIDATED.value
    await db_session.commit()

    third = await edit_plan(db_session, watch.id, second.version, draft())

    assert third.version == 3
    rows = list(
        await db_session.scalars(
            select(PlanVersion).where(PlanVersion.watch_id == watch.id)
        )
    )
    statuses = {row.version: row.status for row in rows}
    assert statuses == {
        1: PlanStatus.SUPERSEDED.value,
        2: PlanStatus.SUPERSEDED.value,
        3: PlanStatus.VALIDATED.value,
    }
    heads = await open_plan_heads(db_session, watch.id)
    assert [head.id for head in heads] == [third.id]


@pytest.mark.asyncio
async def test_post_call_failure_still_records_usage(db_session, monkeypatch):
    watch = await make_watch(db_session)
    plan = await create_plan_request(db_session, watch.id)
    plan_id = plan.id

    def explode(*args, **kwargs):
        raise RuntimeError("post-call failure")

    monkeypatch.setattr("researchflow.services.plans.compile_plan", explode)

    with pytest.raises(RuntimeError, match="post-call failure"):
        await generate_plan_for_version(db_session, plan_id, FakePlanGateway(draft()))

    calls = (await db_session.execute(ModelCall.__table__.select())).all()
    assert len(calls) == 1
    assert calls[0].cost_usd == Decimal("0.000100")
    assert calls[0].prompt_version == PLAN_PROMPT_VERSION
    stored = await db_session.get(PlanVersion, plan_id)
    assert stored.status == PlanStatus.DRAFT.value
    assert stored.plan_json == {}


@pytest.mark.asyncio
async def test_ledger_failure_does_not_replace_the_original_error(db_session, monkeypatch):
    watch = await make_watch(db_session)
    plan = await create_plan_request(db_session, watch.id)
    plan_id = plan.id

    def explode_compile(*args, **kwargs):
        raise RuntimeError("post-call failure")

    def explode_record(*args, **kwargs):
        raise RuntimeError("ledger failure")

    monkeypatch.setattr("researchflow.services.plans.compile_plan", explode_compile)
    monkeypatch.setattr(
        "researchflow.services.plans.record_model_call", explode_record
    )

    with pytest.raises(RuntimeError, match="post-call failure"):
        await generate_plan_for_version(db_session, plan_id, FakePlanGateway(draft()))

    calls = (await db_session.execute(ModelCall.__table__.select())).all()
    assert calls == []
    stored = await db_session.get(PlanVersion, plan_id)
    assert stored.status == PlanStatus.DRAFT.value


@pytest.mark.asyncio
async def test_plan_validation_error_records_the_paid_call(db_session):
    watch = await make_watch(db_session)
    watch_id = watch.id
    plan = await create_plan_request(db_session, watch_id)
    plan_id = plan.id
    gateway = InvalidPlanGateway(draft())

    with pytest.raises(LLMValidationError):
        await generate_plan_for_version(db_session, plan_id, gateway)

    assert gateway.calls == 1
    calls = (await db_session.execute(ModelCall.__table__.select())).all()
    assert len(calls) == 1
    assert calls[0].watch_id == watch_id
    assert calls[0].run_id is None
    assert calls[0].stage == "PLAN"
    assert calls[0].agent == "plan"
    assert calls[0].cost_usd == Decimal("0.000321")
    assert calls[0].prompt_version == PLAN_PROMPT_VERSION
    assert calls[0].provider_model == "fake-provider-model"

    stored = await db_session.get(PlanVersion, plan_id)
    assert stored is not None
    assert stored.status == PlanStatus.DRAFT.value
    assert stored.plan_json == {}
    assert stored.validation_json == {}


@pytest.mark.asyncio
async def test_plan_validation_error_ledger_failure_keeps_original_error(
    db_session, monkeypatch, caplog
):
    watch = await make_watch(db_session)
    plan = await create_plan_request(db_session, watch.id)
    plan_id = plan.id
    gateway = InvalidPlanGateway(draft())

    def explode_record(*args, **kwargs):
        raise RuntimeError("ledger failure")

    monkeypatch.setattr(
        "researchflow.services.plans.record_model_call", explode_record
    )

    with pytest.raises(LLMValidationError):
        await generate_plan_for_version(db_session, plan_id, gateway)

    assert gateway.calls == 1
    assert "failed to record model call" in caplog.text
    calls = (await db_session.execute(ModelCall.__table__.select())).all()
    assert calls == []
    stored = await db_session.get(PlanVersion, plan_id)
    assert stored is not None
    assert stored.status == PlanStatus.DRAFT.value
    assert stored.plan_json == {}


@pytest.mark.asyncio
async def test_plan_request_creates_plan_and_worker_job_atomically(db_session):
    watch = await make_watch(db_session)

    plan = await create_plan_request(db_session, watch.id)

    job = await db_session.scalar(
        select(Job).where(
            Job.kind == "generate_plan",
            Job.payload["plan_version_id"].astext == str(plan.id),
        )
    )
    assert job is not None
    assert job.status == "PENDING"
    assert job.payload == {"plan_version_id": str(plan.id)}


@pytest.mark.asyncio
async def test_plan_request_stores_research_brief_for_the_worker(db_session):
    watch = await make_watch(db_session)
    brief = "重点研究长期记忆、评测方法与 2020 年以来的进展。"

    plan = await create_plan_request(
        db_session, watch.id, research_brief=brief
    )

    job = await db_session.scalar(
        select(Job).where(
            Job.kind == "generate_plan",
            Job.payload["plan_version_id"].astext == str(plan.id),
        )
    )
    assert job is not None
    assert job.payload == {
        "plan_version_id": str(plan.id),
        "research_brief": brief,
    }


@pytest.mark.asyncio
async def test_plan_request_rejects_overlong_research_brief_without_writes(db_session):
    watch = await make_watch(db_session)

    with pytest.raises(PlanError) as exc:
        await create_plan_request(
            db_session,
            watch.id,
            research_brief="x" * (MAX_RESEARCH_BRIEF_CHARS + 1),
        )

    assert exc.value.code == "RESEARCH_BRIEF_TOO_LONG"
    assert (
        await db_session.scalar(select(func.count()).select_from(PlanVersion))
    ) == 0
    assert (
        await db_session.scalar(
            select(func.count(Job.id)).where(Job.kind == "generate_plan")
        )
    ) == 0


@pytest.mark.asyncio
async def test_generation_forwards_research_brief_to_the_plan_prompt(db_session):
    watch = await make_watch(db_session)
    plan = await create_plan_request(db_session, watch.id)
    gateway = CapturingPlanGateway(draft())
    brief = "只关注 2021 年后的评测方法。"

    await generate_plan_for_version(
        db_session, plan.id, gateway, research_brief=brief
    )

    assert gateway.kwargs is not None
    assert brief in gateway.kwargs["user"]
