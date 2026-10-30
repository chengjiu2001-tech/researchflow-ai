import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, time

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.connectors.base import SourcePaper
from researchflow.enums import ScreeningStatus
from researchflow.models import (
    Paper,
    PaperIdentifier,
    PaperSource,
    PaperVersion,
    SourceRecordSnapshot,
    WatchPaper,
    utcnow,
)
from researchflow.services.identity import content_hash, normalize_doi, parse_arxiv_id


class IdentityConflict(RuntimeError):
    pass


@dataclass(frozen=True)
class IngestResult:
    paper: Paper
    created_paper: bool
    created_watch_paper: bool
    watch_paper: WatchPaper


async def _identifier_paper(session: AsyncSession, namespace: str, identifier: str) -> Paper | None:
    record = await session.scalar(
        select(PaperIdentifier).where(
            PaperIdentifier.namespace == namespace,
            PaperIdentifier.identifier == identifier,
        )
    )
    if record is None:
        return None
    return await session.get(Paper, record.paper_id)


async def _ensure_identifier(
    session: AsyncSession, paper: Paper, namespace: str, identifier: str, *, primary: bool = False
) -> None:
    existing = await session.scalar(
        select(PaperIdentifier).where(
            PaperIdentifier.namespace == namespace,
            PaperIdentifier.identifier == identifier,
        )
    )
    if existing is not None and existing.paper_id != paper.id:
        raise IdentityConflict(
            f"{namespace}:{identifier} already belongs to paper {existing.paper_id}"
        )
    if primary:
        other_primaries = await session.scalars(
            select(PaperIdentifier).where(
                PaperIdentifier.paper_id == paper.id,
                PaperIdentifier.is_primary.is_(True),
            )
        )
        for record in other_primaries:
            if record is not existing:
                record.is_primary = False
    if existing is None:
        session.add(
            PaperIdentifier(
                paper_id=paper.id,
                namespace=namespace,
                identifier=identifier,
                is_primary=primary,
            )
        )
    elif primary:
        existing.is_primary = True


async def _demote_current_snapshots(
    session: AsyncSession, source: str, source_record_id: str
) -> None:
    current_snapshots = await session.scalars(
        select(SourceRecordSnapshot).where(
            SourceRecordSnapshot.source == source,
            SourceRecordSnapshot.source_record_id == source_record_id,
            SourceRecordSnapshot.is_current.is_(True),
        )
    )
    for current in current_snapshots:
        current.is_current = False


async def ingest_source_paper(
    session: AsyncSession, watch_id: uuid.UUID, source_paper: SourcePaper
) -> IngestResult:
    doi = normalize_doi(source_paper.doi)
    arxiv = parse_arxiv_id(source_paper.arxiv_id)
    source_relation = await session.scalar(
        select(PaperSource).where(
            PaperSource.source == source_paper.source,
            PaperSource.source_record_id == source_paper.source_record_id,
        )
    )
    source_paper_existing = (
        await session.get(Paper, source_relation.paper_id) if source_relation is not None else None
    )
    doi_paper = await _identifier_paper(session, "doi", doi) if doi else None
    arxiv_paper = await _identifier_paper(session, "arxiv", arxiv.base) if arxiv else None
    strong_matches = {
        paper.id: paper
        for paper in (source_paper_existing, doi_paper, arxiv_paper)
        if paper is not None
    }
    if len(strong_matches) > 1:
        raise IdentityConflict(
            "source record and DOI/arXiv identifiers point to different papers: "
            f"{[str(paper_id) for paper_id in strong_matches]}"
        )
    paper = next(iter(strong_matches.values()), None)
    created_paper = paper is None
    if paper is None:
        paper = Paper(
            title=source_paper.title.strip() or "(untitled)",
            abstract=source_paper.abstract,
            publication_date=source_paper.publication_date,
            venue=source_paper.venue,
            authors=source_paper.authors,
            license=source_paper.license,
            oa_status=source_paper.oa_status,
            url=source_paper.url,
        )
        session.add(paper)
        await session.flush()
    else:
        if not paper.abstract and source_paper.abstract:
            paper.abstract = source_paper.abstract
        if not paper.url and source_paper.url:
            paper.url = source_paper.url

    if doi:
        await _ensure_identifier(session, paper, "doi", doi, primary=True)
    if arxiv:
        await _ensure_identifier(session, paper, "arxiv", arxiv.base, primary=not bool(doi))

    now = utcnow()
    if source_relation is None:
        source_relation = PaperSource(
            paper_id=paper.id,
            source=source_paper.source,
            source_record_id=source_paper.source_record_id,
            first_seen_at=now,
            last_seen_at=now,
        )
        session.add(source_relation)
    else:
        source_relation.last_seen_at = now

    raw_hash = content_hash(source_paper.raw)
    snapshot = await session.scalar(
        select(SourceRecordSnapshot).where(
            SourceRecordSnapshot.source == source_paper.source,
            SourceRecordSnapshot.source_record_id == source_paper.source_record_id,
            SourceRecordSnapshot.raw_hash == raw_hash,
        )
    )
    if snapshot is None:
        await _demote_current_snapshots(
            session, source_paper.source, source_paper.source_record_id
        )
        session.add(
            SourceRecordSnapshot(
                source=source_paper.source,
                source_record_id=source_paper.source_record_id,
                raw_hash=raw_hash,
                metadata_json=source_paper.raw,
                source_updated_at=source_paper.source_updated_at,
                is_current=True,
            )
        )
    elif not snapshot.is_current:
        await _demote_current_snapshots(
            session, source_paper.source, source_paper.source_record_id
        )
        snapshot.is_current = True

    version_label = source_paper.source_record_id
    version = await session.scalar(
        select(PaperVersion).where(
            PaperVersion.paper_id == paper.id,
            PaperVersion.version_source == source_paper.source,
            PaperVersion.version_label == version_label,
        )
    )
    if version is None:
        published_at = None
        if source_paper.publication_date:
            published_at = datetime.combine(source_paper.publication_date, time.min, tzinfo=UTC)
        session.add(
            PaperVersion(
                paper_id=paper.id,
                version_source=source_paper.source,
                version_label=version_label,
                content_hash=content_hash(
                    {
                        "title": source_paper.title,
                        "abstract": source_paper.abstract,
                        "published": source_paper.publication_date,
                    }
                ),
                published_at=published_at,
                retrieval_method=f"{source_paper.source}:search",
            )
        )

    watch_paper = await session.scalar(
        select(WatchPaper).where(
            WatchPaper.watch_id == watch_id,
            WatchPaper.paper_id == paper.id,
        )
    )
    created_watch_paper = watch_paper is None
    if watch_paper is None:
        watch_paper = WatchPaper(
            watch_id=watch_id,
            paper_id=paper.id,
            inclusion_status=ScreeningStatus.PENDING.value,
        )
        session.add(watch_paper)

    await session.flush()
    return IngestResult(
        paper=paper,
        created_paper=created_paper,
        created_watch_paper=created_watch_paper,
        watch_paper=watch_paper,
    )
