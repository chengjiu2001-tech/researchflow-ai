from datetime import date

import pytest

from researchflow.services.compiler import (
    FieldSpec,
    PlanDraft,
    PlanTimeRange,
    SourceQuery,
    compile_plan,
)


def valid_draft() -> PlanDraft:
    return PlanDraft(
        topic="LLM Agent 长期记忆",
        summary="关注记忆架构与评价指标",
        concepts=["agent memory", "long-term memory"],
        sources=["openalex", "arxiv"],
        time_range=PlanTimeRange(from_=date(2024, 1, 1), to=None),
        source_queries=[
            SourceQuery(source="openalex", query="agent memory"),
            SourceQuery(source="arxiv", query="all:agent memory"),
        ],
        inclusion_rules=["提出或评估长期记忆机制"],
        exclusion_rules=["纯 benchmark 论文"],
        field_schema=[
            FieldSpec(key="memory_architecture", label="记忆架构", type="string"),
            FieldSpec(key="evaluation_metrics", label="评价指标", type="string_list"),
        ],
        estimated_yield={"candidates_per_month": 15},
    )


def test_valid_plan_passes_compiler():
    validation = compile_plan(valid_draft(), {"openalex", "arxiv"})
    assert validation.valid is True
    assert validation.errors == []


def test_every_source_needs_a_query():
    draft = valid_draft().model_copy(
        update={"source_queries": [SourceQuery(source="openalex", query="x")]}
    )
    validation = compile_plan(draft, {"openalex", "arxiv"})
    assert validation.valid is False
    assert any("arxiv" in error for error in validation.errors)


def test_every_allowed_source_must_be_declared():
    draft = valid_draft().model_copy(
        update={
            "sources": ["openalex"],
            "source_queries": [SourceQuery(source="openalex", query="agent memory")],
        }
    )
    validation = compile_plan(draft, {"openalex", "arxiv"})
    assert validation.valid is False
    assert any("arxiv" in error for error in validation.errors)


def test_query_cannot_be_a_url():
    draft = valid_draft().model_copy(
        update={
            "source_queries": [
                SourceQuery(source="openalex", query="https://evil.example/search"),
                SourceQuery(source="arxiv", query="all:memory"),
            ]
        }
    )
    validation = compile_plan(draft, {"openalex", "arxiv"})
    assert validation.valid is False
    assert any("URL" in error for error in validation.errors)


@pytest.mark.parametrize(
    "query",
    [
        "ftp://evil.example/search",
        "file:///tmp/paper-list",
        "//evil.example/search",
        "http ://evil.example/search",
        "https : // evil.example/search",
        "www.evil.example/search",
    ],
)
def test_query_url_variants_are_rejected(query):
    draft = valid_draft().model_copy(
        update={
            "source_queries": [
                SourceQuery(source="openalex", query=query),
                SourceQuery(source="arxiv", query="all:memory"),
            ]
        }
    )
    validation = compile_plan(draft, {"openalex", "arxiv"})
    assert validation.valid is False
    assert any("URL" in error for error in validation.errors)


def test_query_with_punctuation_is_still_valid():
    draft = valid_draft().model_copy(
        update={
            "source_queries": [
                SourceQuery(
                    source="openalex",
                    query='"agent memory" AND (survey OR review) -benchmark?',
                ),
                SourceQuery(source="arxiv", query='all:"agent memory" AND cat:cs.AI'),
            ]
        }
    )
    validation = compile_plan(draft, {"openalex", "arxiv"})
    assert validation.valid is True
    assert validation.errors == []


def test_duplicate_source_queries_are_rejected():
    draft = valid_draft().model_copy(
        update={
            "source_queries": [
                SourceQuery(source="openalex", query="agent memory"),
                SourceQuery(source="openalex", query="agent memory OR recall"),
                SourceQuery(source="arxiv", query="all:agent memory"),
            ]
        }
    )
    validation = compile_plan(draft, {"openalex", "arxiv"})
    assert validation.valid is False
    assert any(
        "at most one query per source" in error for error in validation.errors
    )


def test_duplicate_field_keys_are_rejected():
    draft = valid_draft().model_copy(
        update={
            "field_schema": [
                FieldSpec(key="metric", label="A", type="string"),
                FieldSpec(key="metric", label="B", type="number"),
            ]
        }
    )
    validation = compile_plan(draft, {"openalex", "arxiv"})
    assert validation.valid is False
    assert any("duplicate" in error for error in validation.errors)


def test_arxiv_query_requires_a_field_prefix():
    draft = valid_draft().model_copy(
        update={
            "source_queries": [
                SourceQuery(source="openalex", query="agent memory"),
                SourceQuery(source="arxiv", query="agent memory"),
            ]
        }
    )
    validation = compile_plan(draft, {"openalex", "arxiv"})
    assert validation.valid is False
    assert any("field prefix" in error for error in validation.errors)


def test_openalex_query_rejects_arxiv_field_prefix():
    draft = valid_draft().model_copy(
        update={
            "source_queries": [
                SourceQuery(source="openalex", query="all:agent memory"),
                SourceQuery(source="arxiv", query="all:agent memory"),
            ]
        }
    )
    validation = compile_plan(draft, {"openalex", "arxiv"})
    assert validation.valid is False
    assert any("OpenAlex search syntax" in error for error in validation.errors)
