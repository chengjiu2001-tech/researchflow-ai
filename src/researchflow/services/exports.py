import csv
import io
import unicodedata
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.enums import DecisionSource
from researchflow.models import (
    Paper,
    PaperIdentifier,
    PaperSource,
    ScreeningDecision,
    WatchPaper,
)

CSV_HEADERS = (
    "Title",
    "Authors",
    "Publication Date",
    "Year",
    "Journal",
    "DOI",
    "arXiv ID",
    "URL",
    "Abstract",
    "Inclusion Status",
    "Decision Source",
    "Auto Decision",
    "Auto Confidence",
    "Auto Rationale",
    "Criteria Hit",
    "Human Note",
    "Sources",
    "Paper ID",
    "Watch Paper ID",
)


@dataclass(slots=True)
class ExportPaper:
    watch_paper_id: uuid.UUID
    paper_id: uuid.UUID
    title: str
    abstract: str | None = None
    authors: list[str] = field(default_factory=list)
    publication_date: date | None = None
    venue: str | None = None
    url: str | None = None
    doi: str | None = None
    arxiv_id: str | None = None
    sources: list[str] = field(default_factory=list)
    status: str = "PENDING"
    decision_source: str = DecisionSource.AUTO.value
    auto_decision: str | None = None
    auto_rationale: str | None = None
    auto_confidence: str | None = None
    criteria_hit: list[str] = field(default_factory=list)
    human_note: str | None = None


async def load_export_papers(
    session: AsyncSession,
    watch_id: uuid.UUID,
    *,
    status: str = "ALL",
    q: str = "",
) -> list[ExportPaper]:
    """Load the full live paper set for a watch, independent of UI pagination."""
    filters = [WatchPaper.watch_id == watch_id]
    if status != "ALL":
        filters.append(WatchPaper.inclusion_status == status)
    stripped_q = q.strip()
    if stripped_q:
        filters.append(Paper.title.ilike(f"%{stripped_q}%"))

    rows = (
        await session.execute(
            select(WatchPaper, Paper)
            .join(Paper, Paper.id == WatchPaper.paper_id)
            .where(*filters)
            .order_by(
                Paper.publication_date.desc().nullslast(), Paper.title, Paper.id
            )
        )
    ).all()
    if not rows:
        return []

    paper_ids = [paper.id for _, paper in rows]
    watch_paper_ids = [watch_paper.id for watch_paper, _ in rows]

    identifier_rows = (
        await session.execute(
            select(PaperIdentifier)
            .where(PaperIdentifier.paper_id.in_(paper_ids))
            .order_by(PaperIdentifier.is_primary.desc(), PaperIdentifier.id)
        )
    ).scalars()
    identifiers: dict[uuid.UUID, dict[str, str]] = {}
    for identifier in identifier_rows:
        identifiers.setdefault(identifier.paper_id, {}).setdefault(
            identifier.namespace.lower(), identifier.identifier
        )

    source_rows = (
        await session.execute(
            select(PaperSource.paper_id, PaperSource.source)
            .where(PaperSource.paper_id.in_(paper_ids))
            .order_by(PaperSource.source)
        )
    ).all()
    sources: dict[uuid.UUID, list[str]] = {}
    for paper_id, source in source_rows:
        sources.setdefault(paper_id, []).append(source)

    decisions = (
        await session.execute(
            select(ScreeningDecision)
            .where(ScreeningDecision.watch_paper_id.in_(watch_paper_ids))
            .order_by(ScreeningDecision.created_at, ScreeningDecision.id)
        )
    ).scalars().all()
    latest_auto: dict[uuid.UUID, ScreeningDecision] = {}
    latest_human: dict[uuid.UUID, ScreeningDecision] = {}
    for decision in decisions:
        target = (
            latest_human
            if decision.decision_source == DecisionSource.HUMAN.value
            else latest_auto
        )
        target[decision.watch_paper_id] = decision

    papers: list[ExportPaper] = []
    for watch_paper, paper in rows:
        paper_identifiers = identifiers.get(paper.id, {})
        auto = latest_auto.get(watch_paper.id)
        human = latest_human.get(watch_paper.id)
        papers.append(
            ExportPaper(
                watch_paper_id=watch_paper.id,
                paper_id=paper.id,
                title=paper.title,
                abstract=paper.abstract,
                authors=list(paper.authors or []),
                publication_date=paper.publication_date,
                venue=paper.venue,
                url=paper.url,
                doi=paper_identifiers.get("doi"),
                arxiv_id=paper_identifiers.get("arxiv"),
                sources=sources.get(paper.id, []),
                status=watch_paper.inclusion_status,
                decision_source=watch_paper.decision_source,
                auto_decision=auto.decision if auto else None,
                auto_rationale=auto.rationale if auto else None,
                auto_confidence=auto.confidence_band if auto else None,
                criteria_hit=list(auto.criteria_hit or []) if auto else [],
                human_note=human.rationale if human else None,
            )
        )
    return papers


def _date_text(value: date | None) -> str:
    return value.isoformat() if value else ""


def _year_text(value: date | None) -> str:
    return str(value.year) if value else ""


def _single_line(value: str | None) -> str:
    if not value:
        return ""
    return " ".join(value.split())


def render_csv(papers: Sequence[ExportPaper]) -> str:
    """Render an Excel/EndNote-friendly UTF-8 CSV with a leading BOM."""
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\r\n")
    writer.writerow(CSV_HEADERS)
    for paper in papers:
        writer.writerow(
            [
                paper.title,
                "; ".join(paper.authors),
                _date_text(paper.publication_date),
                _year_text(paper.publication_date),
                paper.venue or "",
                paper.doi or "",
                paper.arxiv_id or "",
                paper.url or "",
                paper.abstract or "",
                paper.status,
                paper.decision_source,
                paper.auto_decision or "",
                paper.auto_confidence or "",
                paper.auto_rationale or "",
                "; ".join(paper.criteria_hit),
                paper.human_note or "",
                "; ".join(paper.sources),
                str(paper.paper_id),
                str(paper.watch_paper_id),
            ]
        )
    return chr(0xFEFF) + output.getvalue()


def _ris_line(tag: str, value: str | None) -> str:
    cleaned = _single_line(value)
    return f"{tag}  - {cleaned}\n" if cleaned else ""


def _ris_note(paper: ExportPaper) -> str:
    parts = [
        f"ResearchFlow status: {paper.status}",
        f"decision source: {paper.decision_source}",
    ]
    if paper.auto_confidence:
        parts.append(f"auto confidence: {paper.auto_confidence}")
    if paper.auto_rationale:
        parts.append(f"auto rationale: {_single_line(paper.auto_rationale)}")
    if paper.human_note:
        parts.append(f"human note: {_single_line(paper.human_note)}")
    if paper.sources:
        parts.append(f"sources: {', '.join(paper.sources)}")
    return "; ".join(parts)


def render_ris(papers: Sequence[ExportPaper]) -> str:
    """Render RIS suitable for EndNote's RIS import filter."""
    blocks: list[str] = []
    for paper in papers:
        lines = ["TY  - JOUR\n"]
        lines.append(_ris_line("TI", paper.title))
        for author in paper.authors:
            lines.append(_ris_line("AU", author))
        if paper.publication_date:
            lines.append(_ris_line("PY", _year_text(paper.publication_date)))
            lines.append(_ris_line("DA", _date_text(paper.publication_date)))
        lines.append(_ris_line("JO", paper.venue))
        lines.append(_ris_line("DO", paper.doi))
        if paper.arxiv_id:
            lines.append(_ris_line("AN", f"arXiv:{paper.arxiv_id}"))
        lines.append(_ris_line("UR", paper.url))
        lines.append(_ris_line("AB", paper.abstract))
        for criterion in paper.criteria_hit:
            lines.append(_ris_line("KW", criterion))
        lines.append(_ris_line("N1", _ris_note(paper)))
        lines.append("DB  - ResearchFlow AI\n")
        lines.append("ER  - \n\n")
        blocks.append("".join(lines))
    return "".join(blocks)


def _bib_escape(value: str | None) -> str:
    if not value:
        return ""
    text = _single_line(value)
    replacements = (
        ("\\", r"\textbackslash{}"),
        ("{", r"\{"),
        ("}", r"\}"),
        ("&", r"\&"),
        ("%", r"\%"),
        ("$", r"\$"),
        ("#", r"\#"),
        ("_", r"\_"),
        ("^", r"\^{}"),
        ("~", r"\textasciitilde{}"),
    )
    for old, new in replacements:
        text = text.replace(old, new)
    return text


def _ascii_slug(value: str, fallback: str) -> str:
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    slug = "".join(char.lower() for char in normalized if char.isalnum())
    return slug[:24] or fallback


def _bib_key(paper: ExportPaper) -> str:
    author = paper.authors[0] if paper.authors else ""
    surname = author.split()[-1] if author.split() else ""
    first_word = paper.title.split()[0] if paper.title.split() else ""
    return "_".join(
        (
            _ascii_slug(surname, "anon"),
            _year_text(paper.publication_date) or "nd",
            _ascii_slug(first_word, "paper"),
            paper.paper_id.hex[:8],
        )
    )


def _bib_note(paper: ExportPaper) -> str:
    parts = [f"ResearchFlow status: {paper.status}"]
    if paper.decision_source:
        parts.append(f"decision source: {paper.decision_source}")
    if paper.auto_confidence:
        parts.append(f"auto confidence: {paper.auto_confidence}")
    if paper.auto_rationale:
        parts.append(f"auto rationale: {paper.auto_rationale}")
    if paper.human_note:
        parts.append(f"human note: {paper.human_note}")
    if paper.sources:
        parts.append(f"sources: {', '.join(paper.sources)}")
    return "; ".join(parts)


def render_bibtex(papers: Sequence[ExportPaper]) -> str:
    """Render UTF-8 BibTeX with stable citation keys and escaped field values."""
    entries: list[str] = []
    for paper in papers:
        entry_type = "article" if paper.venue else "misc"
        fields: list[tuple[str, str]] = [
            ("title", paper.title),
            ("author", " and ".join(paper.authors)),
            ("year", _year_text(paper.publication_date)),
            ("date", _date_text(paper.publication_date)),
        ]
        if paper.venue:
            fields.append(("journal", paper.venue))
        if paper.doi:
            fields.append(("doi", paper.doi))
        if paper.arxiv_id:
            fields.append(("eprint", paper.arxiv_id))
            fields.append(("archivePrefix", "arXiv"))
            if not paper.venue:
                fields.append(("howpublished", "arXiv preprint"))
        if paper.url:
            fields.append(("url", paper.url))
        if paper.abstract:
            fields.append(("abstract", paper.abstract))
        if paper.criteria_hit:
            fields.append(("keywords", ", ".join(paper.criteria_hit)))
        fields.append(("note", _bib_note(paper)))

        body = ",\n".join(
            f"  {name} = {{{_bib_escape(value)}}}"
            for name, value in fields
            if value
        )
        entries.append(f"@{entry_type}{{{_bib_key(paper)},\n{body}\n}}\n")
    return "\n".join(entries)
