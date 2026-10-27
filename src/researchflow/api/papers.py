import uuid
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.db import get_session
from researchflow.models import Paper, PaperIdentifier, Watch, WatchPaper

router = APIRouter(prefix="/watches", tags=["papers"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]
PaperStatus = Literal["ALL", "INCLUDED", "EXCLUDED", "BORDERLINE", "PENDING", "FAILED"]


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
