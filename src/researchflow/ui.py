import uuid
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.db import get_session
from researchflow.models import (
    DatasetVersion,
    Paper,
    PlanVersion,
    Run,
    RunPaper,
    RunSource,
    RunStage,
    Watch,
    WatchPaper,
)
from researchflow.services.runs import RUN_STAGE_NAMES

router = APIRouter(include_in_schema=False)
SessionDep = Annotated[AsyncSession, Depends(get_session)]
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
DISPLAY_TZ = timezone(timedelta(hours=8))
PAPER_STATUSES = ("ALL", "INCLUDED", "EXCLUDED", "BORDERLINE", "PENDING", "FAILED")


def local_time(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(DISPLAY_TZ).strftime("%Y-%m-%d %H:%M")


def safe_http_url(value: str | None) -> str:
    if not value:
        return ""
    parsed = urlparse(value)
    if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
        return value
    return ""


templates.env.filters["local_time"] = local_time
templates.env.filters["safe_http_url"] = safe_http_url


@router.get("/", response_class=HTMLResponse)
async def index(request: Request, session: SessionDep):
    watches = (
        await session.scalars(select(Watch).order_by(Watch.created_at.desc()))
    ).all()
    return templates.TemplateResponse(request, "index.html", {"watches": watches})


@router.get("/watches/{watch_id}", response_class=HTMLResponse)
async def watch_page(
    watch_id: uuid.UUID,
    request: Request,
    session: SessionDep,
):
    watch = await session.get(Watch, watch_id)
    if watch is None:
        raise HTTPException(status_code=404, detail="watch not found")
    latest_plan = await session.scalar(
        select(PlanVersion)
        .where(PlanVersion.watch_id == watch.id)
        .order_by(PlanVersion.version.desc())
        .limit(1)
    )
    runs = (
        await session.scalars(
            select(Run)
            .where(Run.watch_id == watch.id)
            .order_by(Run.created_at.desc())
            .limit(20)
        )
    ).all()
    run_counts: dict[uuid.UUID, int] = {}
    if runs:
        count_rows = await session.execute(
            select(RunPaper.run_id, func.count())
            .where(RunPaper.run_id.in_([run.id for run in runs]))
            .group_by(RunPaper.run_id)
        )
        run_counts = {run_id: count for run_id, count in count_rows}
    datasets = (
        await session.scalars(
            select(DatasetVersion)
            .where(DatasetVersion.watch_id == watch.id)
            .order_by(DatasetVersion.version_number.desc())
        )
    ).all()
    included_count = (
        await session.scalar(
            select(func.count())
            .select_from(WatchPaper)
            .where(
                WatchPaper.watch_id == watch.id,
                WatchPaper.inclusion_status == "INCLUDED",
            )
        )
        or 0
    )
    return templates.TemplateResponse(
        request,
        "watch.html",
        {
            "watch": watch,
            "latest_plan": latest_plan,
            "runs": runs,
            "run_counts": run_counts,
            "datasets": datasets,
            "included_count": included_count,
        },
    )


@router.get("/runs/{run_id}", response_class=HTMLResponse)
async def run_page(
    run_id: uuid.UUID,
    request: Request,
    session: SessionDep,
):
    run = await session.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")
    watch = await session.get(Watch, run.watch_id)
    stages = (
        await session.scalars(
            select(RunStage)
            .where(RunStage.run_id == run.id)
            .order_by(RunStage.stage)
        )
    ).all()
    stage_order = {name: index for index, name in enumerate(RUN_STAGE_NAMES)}
    stages = sorted(
        stages, key=lambda stage: stage_order.get(stage.stage, len(stage_order))
    )
    run_papers = (
        await session.scalars(select(RunPaper).where(RunPaper.run_id == run.id))
    ).all()
    sources = (
        await session.scalars(
            select(RunSource)
            .where(RunSource.run_id == run.id)
            .order_by(RunSource.source, RunSource.created_at)
        )
    ).all()
    counts = {
        "candidates": len(run_papers),
        "included": sum(1 for paper in run_papers if paper.screening_status == "INCLUDED"),
        "excluded": sum(1 for paper in run_papers if paper.screening_status == "EXCLUDED"),
        "borderline": sum(1 for paper in run_papers if paper.screening_status == "BORDERLINE"),
        "failed": sum(1 for paper in run_papers if paper.screening_status == "FAILED"),
        "pending": sum(1 for paper in run_papers if paper.screening_status == "PENDING"),
    }
    dataset = (
        await session.get(DatasetVersion, run.dataset_version_id)
        if run.dataset_version_id
        else None
    )
    return templates.TemplateResponse(
        request,
        "run.html",
        {
            "run": run,
            "watch": watch,
            "stages": stages,
            "sources": sources,
            "counts": counts,
            "dataset": dataset,
        },
    )


@router.get("/watches/{watch_id}/papers", response_class=HTMLResponse)
async def papers_page(
    watch_id: uuid.UUID,
    request: Request,
    session: SessionDep,
):
    watch = await session.get(Watch, watch_id)
    if watch is None:
        raise HTTPException(status_code=404, detail="watch not found")
    status = request.query_params.get("status", "INCLUDED")
    if status not in PAPER_STATUSES:
        status = "INCLUDED"
    q = request.query_params.get("q", "").strip()[:200]
    statement = (
        select(WatchPaper, Paper)
        .join(Paper, Paper.id == WatchPaper.paper_id)
        .where(WatchPaper.watch_id == watch.id)
    )
    if status != "ALL":
        statement = statement.where(WatchPaper.inclusion_status == status)
    if q:
        statement = statement.where(Paper.title.ilike(f"%{q}%"))
    statement = (
        statement.order_by(
            Paper.publication_date.desc().nullslast(), Paper.title, Paper.id
        )
        .limit(200)
    )
    rows = (await session.execute(statement)).all()
    return templates.TemplateResponse(
        request,
        "papers.html",
        {
            "watch": watch,
            "rows": rows,
            "status": status,
            "q": q,
        },
    )


@router.get("/datasets/{dataset_id}", response_class=HTMLResponse)
async def dataset_page(
    dataset_id: uuid.UUID,
    request: Request,
    session: SessionDep,
):
    dataset = await session.get(DatasetVersion, dataset_id)
    if dataset is None:
        raise HTTPException(status_code=404, detail="dataset not found")
    watch = await session.get(Watch, dataset.watch_id)
    return templates.TemplateResponse(
        request,
        "dataset.html",
        {"dataset": dataset, "watch": watch},
    )
