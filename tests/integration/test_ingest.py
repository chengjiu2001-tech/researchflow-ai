from datetime import date

import pytest

from researchflow.connectors.base import SourcePaper
from researchflow.models import Paper, PaperIdentifier, PaperSource, SourceRecordSnapshot
from researchflow.services.ingest import IdentityConflict, ingest_source_paper


def make_source(
    source: str,
    record_id: str,
    doi: str | None,
    arxiv_id: str | None,
) -> SourcePaper:
    return SourcePaper(
        source=source,
        source_record_id=record_id,
        title="Memory Architectures for Long-Horizon Agents",
        abstract="A two-tier memory architecture.",
        publication_date=date(2025, 1, 3),
        authors=["Ada Lovelace"],
        doi=doi,
        arxiv_id=arxiv_id,
        url="https://example.org/paper",
        license="cc-by",
        oa_status="gold",
        venue="Example",
        source_updated_at=None,
        raw={"id": record_id, "title": "Memory Architectures for Long-Horizon Agents"},
    )


@pytest.mark.asyncio
async def test_same_doi_from_two_sources_merges(db_session):
    from researchflow.models import Watch

    watch = Watch(name="memory", question="agent memory", sources=["openalex", "arxiv"])
    db_session.add(watch)
    await db_session.flush()

    first = await ingest_source_paper(
        db_session,
        watch.id,
        make_source("openalex", "W1", "https://doi.org/10.1234/ABC", None),
    )
    second = await ingest_source_paper(
        db_session,
        watch.id,
        make_source("arxiv", "2501.01234v1", "10.1234/abc", "2501.01234"),
    )
    await db_session.commit()

    papers = (await db_session.execute(Paper.__table__.select())).all()
    assert len(papers) == 1
    assert first.paper.id == second.paper.id
    identifiers = (await db_session.execute(PaperIdentifier.__table__.select())).all()
    assert {row.identifier for row in identifiers} == {"10.1234/abc", "2501.01234"}
    sources = (await db_session.execute(PaperSource.__table__.select())).all()
    assert len(sources) == 2


@pytest.mark.asyncio
async def test_repeated_ingest_is_idempotent(db_session):
    from researchflow.models import Watch

    watch = Watch(name="memory", question="agent memory", sources=["openalex"])
    db_session.add(watch)
    await db_session.flush()
    source = make_source("openalex", "W1", None, None)
    first = await ingest_source_paper(db_session, watch.id, source)
    second = await ingest_source_paper(db_session, watch.id, source)
    await db_session.commit()

    assert first.paper.id == second.paper.id
    assert len((await db_session.execute(Paper.__table__.select())).all()) == 1
    assert len((await db_session.execute(SourceRecordSnapshot.__table__.select())).all()) == 1


@pytest.mark.asyncio
async def test_conflicting_strong_ids_are_not_auto_merged(db_session):
    from researchflow.models import Watch

    watch = Watch(name="memory", question="agent memory", sources=["openalex", "arxiv"])
    db_session.add(watch)
    await db_session.flush()
    await ingest_source_paper(
        db_session, watch.id, make_source("openalex", "W1", "10.1000/one", None)
    )
    await ingest_source_paper(
        db_session, watch.id, make_source("arxiv", "2501.00001v1", "10.1000/two", "2501.00001")
    )
    with pytest.raises(IdentityConflict):
        await ingest_source_paper(
            db_session,
            watch.id,
            make_source("arxiv", "2501.00002v1", "10.1000/one", "2501.00001"),
        )
