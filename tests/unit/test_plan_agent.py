from datetime import date
from decimal import Decimal

import pytest

from researchflow.llm.gateway import LLMResult, LLMUsage
from researchflow.llm.plan_agent import (
    MAX_RESEARCH_BRIEF_CHARS,
    PLAN_MAX_TOKENS,
    PLAN_PROMPT_VERSION,
    PlanAgent,
)
from researchflow.models import Watch
from researchflow.services.compiler import (
    FieldSpec,
    PlanDraft,
    PlanTimeRange,
    SourceQuery,
)


class CapturingGateway:
    def __init__(self, draft: PlanDraft) -> None:
        self.draft = draft
        self.kwargs: dict | None = None

    async def complete_json(self, **kwargs):
        self.kwargs = kwargs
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
        time_range=PlanTimeRange(from_=date(2024, 1, 1), to=None),
        source_queries=[
            SourceQuery(source="openalex", query="agent memory"),
            SourceQuery(source="arxiv", query="all:agent memory"),
        ],
        inclusion_rules=["must study memory"],
        exclusion_rules=["not a research paper"],
        field_schema=[FieldSpec(key="memory_type", label="Memory type", type="string")],
        estimated_yield={"candidates_per_month": 1},
    )


def watch() -> Watch:
    return Watch(
        name="Agent memory",
        question="How do agents remember?",
        description="A broad memory question.",
        sources=["openalex", "arxiv"],
        time_range={"from": "2024-01-01", "to": None},
        schedule_json={},
        budget_json={},
    )


@pytest.mark.asyncio
async def test_plan_agent_uses_research_brief_as_the_primary_basis():
    gateway = CapturingGateway(draft())
    agent = PlanAgent(gateway)
    brief = "研究 2020 年以来的智能体长期记忆系统，重点关注评测方法与更新频率。"

    result = await agent.draft(watch(), research_brief=brief)

    assert result.draft is gateway.draft
    assert PLAN_PROMPT_VERSION == "plan.v3"
    assert MAX_RESEARCH_BRIEF_CHARS == 6000
    assert gateway.kwargs is not None
    user = gateway.kwargs["user"]
    assert brief in user
    assert "优先采用" in user
    assert "openalex, arxiv" in user
    assert "截止日期可以为空" in user
    assert gateway.kwargs["response_model"] is PlanDraft


@pytest.mark.asyncio
async def test_plan_agent_reserves_output_headroom_for_thinking():
    gateway = CapturingGateway(draft())
    agent = PlanAgent(gateway)

    await agent.draft(watch(), research_brief="研究智能体的长期记忆。")

    assert gateway.kwargs is not None
    assert gateway.kwargs["thinking"] is True
    assert gateway.kwargs["max_tokens"] == PLAN_MAX_TOKENS
    # Thinking tokens share the completion budget. A 3k cap leaves too little
    # room for the JSON plan and produced empty or truncated responses.
    assert PLAN_MAX_TOKENS >= 12000


@pytest.mark.asyncio
async def test_plan_agent_without_brief_keeps_generation_instructions():
    gateway = CapturingGateway(draft())
    agent = PlanAgent(gateway)

    await agent.draft(watch())

    assert gateway.kwargs is not None
    user = gateway.kwargs["user"]
    assert "研究问题：How do agents remember?" in user
    assert "用户提供的研究问题描述" not in user
    assert "请生成概念、逐源查询、纳入/排除规则、字段 Schema 和产出估计。" in user
