from decimal import Decimal

import pytest

from researchflow.llm.gateway import LLMError, LLMResult, LLMUsage, LLMValidationError
from researchflow.llm.screen_agent import (
    ScreenAgent,
    ScreeningBatchResult,
    ScreeningDecisionItem,
    ScreeningRecord,
    ScreeningValidationError,
)
from researchflow.services.compiler import FieldSpec, PlanDraft, PlanTimeRange, SourceQuery


def plan() -> PlanDraft:
    return PlanDraft(
        topic="Agent memory",
        summary="memory",
        concepts=["agent memory"],
        sources=["openalex"],
        time_range=PlanTimeRange(),
        source_queries=[SourceQuery(source="openalex", query="agent memory")],
        inclusion_rules=["must study memory"],
        exclusion_rules=["not a research paper"],
        field_schema=[FieldSpec(key="memory_type", label="Memory type", type="string")],
        estimated_yield={},
    )


def decision(record_id: str, verdict: str = "INCLUDE") -> ScreeningDecisionItem:
    return ScreeningDecisionItem(
        record_id=record_id,
        decision=verdict,
        criteria_hit=["must study memory"],
        rationale="yes",
        confidence_band="HIGH",
    )


class FakeScreenGateway:
    def __init__(self, result: ScreeningBatchResult | object):
        self.result = result
        self.calls = 0
        self.kwargs: dict = {}

    async def complete_json(self, **kwargs):
        self.calls += 1
        self.kwargs = kwargs
        return LLMResult(
            content=self.result,
            model=kwargs["model"],
            provider_model="fake",
            usage=LLMUsage(10, 0, 5),
            cost_usd=Decimal("0.000010"),
            request_id="r",
            input_hash="h" * 64,
        )


@pytest.mark.asyncio
async def test_screen_agent_rejects_a_missing_decision():
    records = [
        ScreeningRecord(record_id="a", title="A", abstract="abstract a"),
        ScreeningRecord(record_id="b", title="B", abstract="abstract b"),
    ]
    gateway = FakeScreenGateway(
        ScreeningBatchResult(
            decisions=[
                ScreeningDecisionItem(
                    record_id="a",
                    decision="INCLUDE",
                    criteria_hit=["must study memory"],
                    rationale="yes",
                    confidence_band="HIGH",
                )
            ]
        )
    )
    with pytest.raises(LLMError) as exc:
        await ScreenAgent(gateway).screen_batch(plan(), records)
    assert isinstance(exc.value, ScreeningValidationError)
    assert exc.value.result.cost_usd == Decimal("0.000010")


@pytest.mark.asyncio
async def test_screen_agent_rejects_a_duplicate_decision():
    records = [
        ScreeningRecord(record_id="a", title="A", abstract="abstract a"),
        ScreeningRecord(record_id="b", title="B", abstract="abstract b"),
    ]
    gateway = FakeScreenGateway(
        ScreeningBatchResult(decisions=[decision("a"), decision("a"), decision("b")])
    )
    with pytest.raises(ScreeningValidationError) as exc:
        await ScreenAgent(gateway).screen_batch(plan(), records)
    assert "duplicates" in str(exc.value)
    assert exc.value.result.cost_usd == Decimal("0.000010")


@pytest.mark.asyncio
async def test_screen_agent_rejects_an_unknown_decision_id():
    records = [ScreeningRecord(record_id="a", title="A", abstract="abstract a")]
    gateway = FakeScreenGateway(ScreeningBatchResult(decisions=[decision("other")]))
    with pytest.raises(ScreeningValidationError):
        await ScreenAgent(gateway).screen_batch(plan(), records)


@pytest.mark.asyncio
async def test_screen_agent_rejects_unexpected_content_with_the_paid_result():
    records = [ScreeningRecord(record_id="a", title="A", abstract="abstract a")]
    gateway = FakeScreenGateway({"decisions": []})
    with pytest.raises(ScreeningValidationError) as exc:
        await ScreenAgent(gateway).screen_batch(plan(), records)
    assert exc.value.result.input_hash == "h" * 64


@pytest.mark.asyncio
async def test_screen_agent_translates_a_gateway_validation_error_with_the_paid_result():
    records = [ScreeningRecord(record_id="a", title="A", abstract="abstract a")]
    paid_result = LLMResult(
        content=ScreeningBatchResult(decisions=[]),
        model="deepseek-flash",
        provider_model="deepseek-flash",
        usage=LLMUsage(11, 2, 3),
        cost_usd=Decimal("0.000020"),
        request_id="req-invalid-schema",
        input_hash="i" * 64,
    )

    class InvalidSchemaGateway:
        async def complete_json(self, **kwargs):
            raise LLMValidationError("response failed schema validation", paid_result)

    with pytest.raises(ScreeningValidationError) as exc:
        await ScreenAgent(InvalidSchemaGateway()).screen_batch(plan(), records)

    assert exc.value.result is paid_result


@pytest.mark.asyncio
async def test_screen_agent_disables_thinking_and_reserves_output_headroom():
    records = [ScreeningRecord(record_id="a", title="A", abstract="abstract a")]
    gateway = FakeScreenGateway(ScreeningBatchResult(decisions=[decision("a")]))

    await ScreenAgent(gateway).screen_batch(plan(), records)

    assert gateway.kwargs["thinking"] is False
    assert gateway.kwargs["max_tokens"] == 6000


@pytest.mark.asyncio
async def test_screen_agent_returns_exact_decisions():
    records = [
        ScreeningRecord(record_id="a", title="A", abstract="abstract a"),
        ScreeningRecord(record_id="b", title="B", abstract="abstract b"),
    ]
    gateway = FakeScreenGateway(
        ScreeningBatchResult(
            decisions=[
                ScreeningDecisionItem(
                    record_id="a",
                    decision="INCLUDE",
                    criteria_hit=["must study memory"],
                    rationale="yes",
                    confidence_band="HIGH",
                ),
                ScreeningDecisionItem(
                    record_id="b",
                    decision="EXCLUDE",
                    criteria_hit=["not a research paper"],
                    rationale="no",
                    confidence_band="MEDIUM",
                ),
            ]
        )
    )
    outcome = await ScreenAgent(gateway).screen_batch(plan(), records)
    assert [item.decision for item in outcome.result.decisions] == ["INCLUDE", "EXCLUDE"]
    assert outcome.result.decisions[0].record_id == "a"
    assert outcome.llm_result.cost_usd == Decimal("0.000010")
