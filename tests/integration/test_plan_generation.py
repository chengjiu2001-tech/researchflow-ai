from decimal import Decimal

import pytest

from researchflow.llm.gateway import LLMResult, LLMUsage
from researchflow.models import ModelCall, Watch
from researchflow.services.compiler import (
    FieldSpec,
    PlanDraft,
    PlanTimeRange,
    SourceQuery,
)
from researchflow.services.plans import (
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


@pytest.mark.asyncio
async def test_plan_request_generates_validated_version_and_records_usage(db_session):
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


@pytest.mark.asyncio
async def test_edit_plan_creates_a_new_validated_version(db_session):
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

    first = await create_plan_request(db_session, watch.id)
    await generate_plan_for_version(db_session, first.id, FakePlanGateway(draft()))
    edited_draft = draft().model_copy(update={"summary": "edited summary"})
    second = await edit_plan(db_session, watch.id, 1, edited_draft)

    assert second.version == 2
    assert second.status == "VALIDATED"
    assert second.plan_json["summary"] == "edited summary"
    await db_session.refresh(first)
    assert first.status == "SUPERSEDED"
