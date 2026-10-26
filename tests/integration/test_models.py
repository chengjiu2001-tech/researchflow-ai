import pytest
from sqlalchemy import select

from researchflow.models import Base, Watch

CORE_TABLES = {
    "watches",
    "plan_versions",
    "schema_versions",
    "runs",
    "run_stages",
    "run_sources",
    "run_papers",
    "papers",
    "paper_identifiers",
    "paper_sources",
    "paper_versions",
    "source_record_snapshots",
    "watch_papers",
    "screening_decisions",
    "extraction_records",
    "field_values",
    "evidence_spans",
    "review_items",
    "review_actions",
    "dataset_versions",
    "model_calls",
    "source_call_logs",
    "jobs",
}


def test_core_tables_are_defined():
    assert CORE_TABLES <= set(Base.metadata.tables)


def test_field_current_index_is_partial_and_unique():
    indexes = {index.name for index in Base.metadata.tables["field_values"].indexes}
    assert "uq_field_values_current" in indexes
    index = next(
        i
        for i in Base.metadata.tables["field_values"].indexes
        if i.name == "uq_field_values_current"
    )
    assert index.unique is True
    assert "is_current" in str(index.dialect_options["postgresql"]["where"])


def test_one_active_run_index_exists():
    indexes = {index.name for index in Base.metadata.tables["runs"].indexes}
    assert "uq_runs_one_active" in indexes


@pytest.mark.asyncio
async def test_watch_round_trip_with_defaults(db_session):
    watch = Watch(name="Agentic RAG", question="What works?")
    db_session.add(watch)
    await db_session.commit()

    stored = (await db_session.execute(select(Watch).where(Watch.id == watch.id))).scalar_one()

    assert stored.status == "DRAFT"
    assert stored.created_at.tzinfo is not None
