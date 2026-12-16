import uuid
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.db import get_session
from researchflow.models import Paper, PaperIdentifier, Watch, WatchPaper
from researchflow.services.exports import (
    load_export_papers,
    render_bibtex,
    render_csv,
    render_ris,
)
from researchflow.services.reviews import ReviewError, review_borderline_paper

router = APIRouter(prefix="/watches", tags=["papers"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]
PaperStatus = Literal["ALL", "INCLUDED", "EXCLUDED", "BORDERLINE", "PENDING", "FAILED"]
ExportFormat = Literal["csv", "ris", "bibtex"]

EXPORT_MEDIA_TYPES = {
    "csv": "text/csv",
    "ris": "application/x-research-info-systems",
    "bibtex": "application/x-bibtex",
}
EXPORT_RENDERERS = {
    "csv": render_csv,
    "ris": render_ris,
    "bibtex": render_bibtex,
}


class PaperReviewRequest(BaseModel):
    decision: Literal["INCLUDED", "EXCLUDED"]
    note: str = Field(default="", max_length=2000)


class PaperListItem(BaseModel):
    id: uuid.UUID
    title: str
    abstract: str | None
    authors: list[str]
    publication_date: date | None
    venue: str | None
    url: str | None
    inclusion_status: str
    identifiers: dict[str, str]


@router.get("/{watch_id}/papers")
async def list_papers(
    watch_id: uuid.UUID,
    session: SessionDep,
    status: PaperStatus = "ALL",
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    watch = await session.get(Watch, watch_id)
    if watch is None:
        return JSONResponse(status_code=404, content={"code": "WATCH_NOT_FOUND"})

    filters = [WatchPaper.watch_id == watch.id]
    if status != "ALL":
        filters.append(WatchPaper.inclusion_status == status)
    stripped_q = q.strip()
    if stripped_q:
        filters.append(Paper.title.ilike(f"%{stripped_q}%"))

    total = await session.scalar(
        select(func.count())
        .select_from(WatchPaper)
        .join(Paper, Paper.id == WatchPaper.paper_id)
        .where(*filters)
    )
    rows = (
        await session.execute(
            select(WatchPaper, Paper)
            .join(Paper, Paper.id == WatchPaper.paper_id)
            .where(*filters)
            .order_by(
                Paper.publication_date.desc().nullslast(), Paper.title, Paper.id
            )
            .offset(offset)
            .limit(limit)
        )
    ).all()

    paper_ids = [paper.id for _, paper in rows]
    identifiers: dict[uuid.UUID, dict[str, str]] = {}
    if paper_ids:
        records = await session.scalars(
            select(PaperIdentifier)
            .where(PaperIdentifier.paper_id.in_(paper_ids))
            .order_by(PaperIdentifier.is_primary.desc(), PaperIdentifier.id)
        )
        for identifier in records:
            per_paper = identifiers.setdefault(identifier.paper_id, {})
            per_paper.setdefault(identifier.namespace, identifier.identifier)

    items = [
        PaperListItem(
            id=paper.id,
            title=paper.title,
            abstract=paper.abstract,
            authors=paper.authors or [],
            publication_date=paper.publication_date,
            venue=paper.venue,
            url=paper.url,
            inclusion_status=watch_paper.inclusion_status,
            identifiers=identifiers.get(paper.id, {}),
        ).model_dump(mode="json")
        for watch_paper, paper in rows
    ]
    return {
        "items": items,
        "total": int(total or 0),
        "limit": limit,
        "offset": offset,
    }


@router.get("/{watch_id}/papers/export")
async def export_papers(
    watch_id: uuid.UUID,
    session: SessionDep,
    format: ExportFormat = "csv",
    status: PaperStatus = "ALL",
    q: str = Query(default="", max_length=200),
):
    watch = await session.get(Watch, watch_id)
    if watch is None:
        return JSONResponse(status_code=404, content={"code": "WATCH_NOT_FOUND"})

    papers = await load_export_papers(
        session,
        watch.id,
        status=status,
        q=q,
    )
    content = EXPORT_RENDERERS[format](papers).encode("utf-8")
    suffix = "bib" if format == "bibtex" else format
    filename = f"researchflow-{status.lower()}-{date.today():%Y%m%d}.{suffix}"
    return Response(
        content=content,
        media_type=EXPORT_MEDIA_TYPES[format],
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-ResearchFlow-Record-Count": str(len(papers)),
            "Cache-Control": "no-store",
        },
    )


@router.post("/{watch_id}/papers/{paper_id}/review")
async def review_paper(
    watch_id: uuid.UUID,
    paper_id: uuid.UUID,
    payload: PaperReviewRequest,
    session: SessionDep,
):
    try:
        result = await review_borderline_paper(
            session,
            watch_id=watch_id,
            paper_id=paper_id,
            decision=payload.decision,
            note=payload.note,
        )
    except ReviewError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"code": exc.code, "message": exc.message},
        )
    return {
        "paper_id": result.paper_id,
        "watch_paper_id": result.watch_paper_id,
        "previous_status": result.previous_status,
        "status": result.status,
        "decision_id": result.decision_id,
    }
