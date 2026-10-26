from dataclasses import replace
from datetime import date

import pytest

from researchflow.connectors.base import SourcePaper
from researchflow.models import Paper, PaperIdentifier, PaperSource, SourceRecordSnapshot
from researchflow.services.identity import content_hash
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
    snapshots = (await db_session.execute(SourceRecordSnapshot.__table__.select())).all()
    assert len(snapshots) == 1
    assert snapshots[0].is_current is True


@pytest.mark.asyncio
async def test_changed_metadata_keeps_a_single_current_snapshot(db_session):
    from researchflow.models import Watch

    watch = Watch(name="memory", question="agent memory", sources=["openalex"])
    db_session.add(watch)
    await db_session.flush()
    first_source = make_source("openalex", "W1", None, None)
    await ingest_source_paper(db_session, watch.id, first_source)
    updated_source = replace(
        first_source,
        abstract="A revised two-tier memory architecture.",
        raw={
            "id": "W1",
            "title": "Memory Architectures for Long-Horizon Agents",
            "revision": 2,
        },
    )
    await ingest_source_paper(db_session, watch.id, updated_source)
    await db_session.commit()

    snapshots = (await db_session.execute(SourceRecordSnapshot.__table__.select())).all()
    assert len(snapshots) == 2
    current = [snapshot for snapshot in snapshots if snapshot.is_current]
    assert len(current) == 1
    assert current[0].raw_hash == content_hash(updated_source.raw)


@pytest.mark.asyncio
async def test_reingesting_previous_metadata_promotes_existing_snapshot(db_session):
    from researchflow.models import Watch

    watch = Watch(name="memory", question="agent memory", sources=["openalex"])
    db_session.add(watch)
    await db_session.flush()
    first_source = make_source("openalex", "W1", None, None)
    updated_source = replace(first_source, raw={"id": "W1", "revision": 2})
    await ingest_source_paper(db_session, watch.id, first_source)
    await ingest_source_paper(db_session, watch.id, updated_source)
    await ingest_source_paper(db_session, watch.id, first_source)
    await db_session.commit()

    snapshots = (await db_session.execute(SourceRecordSnapshot.__table__.select())).all()
    assert len(snapshots) == 2
    current = [snapshot for snapshot in snapshots if snapshot.is_current]
    assert len(current) == 1
    assert current[0].raw_hash == content_hash(first_source.raw)


@pytest.mark.asyncio
async def test_adding_doi_demotes_arxiv_primary_identifier(db_session):
    from researchflow.models import Watch

    watch = Watch(name="memory", question="agent memory", sources=["arxiv"])
    db_session.add(watch)
    await db_session.flush()

    await ingest_source_paper(
        db_session, watch.id, make_source("arxiv", "2501.01234v1", None, "2501.01234")
    )
    await ingest_source_paper(
        db_session,
        watch.id,
        make_source("arxiv", "2501.01234v1", "10.5678/xyz.1", "2501.01234"),
    )
    await db_session.commit()

    identifiers = (await db_session.execute(PaperIdentifier.__table__.select())).all()
    primaries = [row for row in identifiers if row.is_primary]
    assert len(identifiers) == 2
    assert len(primaries) == 1
    assert primaries[0].namespace == "doi"
    assert primaries[0].identifier == "10.5678/xyz.1"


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
