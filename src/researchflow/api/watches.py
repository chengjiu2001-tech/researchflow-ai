import uuid
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.db import get_session
from researchflow.enums import WatchStatus
from researchflow.models import Watch

router = APIRouter(prefix="/watches", tags=["watches"])
ALLOWED_SOURCES = {"openalex", "arxiv"}
SessionDep = Annotated[AsyncSession, Depends(get_session)]


class TimeRange(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    from_: date | None = Field(default=None, alias="from")
    to: date | None = None


class Schedule(BaseModel):
    frequency: Literal["weekly", "monthly"] = "weekly"
    day: str = "SUN"
    time: str = "20:00"
    timezone: str = "Asia/Shanghai"
    catch_up: bool = False


class Budget(BaseModel):
    weekly_usd: float = Field(default=3.0, ge=0)
    baseline_usd: float = Field(default=10.0, ge=0)
    hard_stop: bool = True


class WatchCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    question: str = Field(min_length=3)
    description: str = ""
    sources: list[Literal["openalex", "arxiv"]]
    time_range: TimeRange = Field(default_factory=TimeRange)
    schedule: Schedule = Field(default_factory=Schedule)
    budget: Budget = Field(default_factory=Budget)

    @field_validator("sources")
    @classmethod
    def unique_sources(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("at least one source is required")
        if len(set(value)) != len(value):
            raise ValueError("sources must be unique")
        if set(value) - ALLOWED_SOURCES:
            raise ValueError("unsupported source")
        return value


class WatchPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    question: str | None = Field(default=None, min_length=3)
    description: str | None = None
    time_range: TimeRange | None = None
    schedule: Schedule | None = None
    budget: Budget | None = None


class WatchOut(BaseModel):
    id: uuid.UUID
    name: str
    question: str
    description: str
    sources: list[str]
    time_range: dict
    schedule: dict
    budget: dict
    status: str
    active_plan_version_id: uuid.UUID | None
    active_schema_version_id: uuid.UUID | None
    current_dataset_version_id: uuid.UUID | None


def watch_to_out(watch: Watch) -> WatchOut:
    return WatchOut(
        id=watch.id,
        name=watch.name,
        question=watch.question,
        description=watch.description,
        sources=watch.sources,
        time_range=watch.time_range,
        schedule=watch.schedule_json,
        budget=watch.budget_json,
        status=watch.status,
        active_plan_version_id=watch.active_plan_version_id,
        active_schema_version_id=watch.active_schema_version_id,
        current_dataset_version_id=watch.current_dataset_version_id,
    )


async def _get_watch(session: AsyncSession, watch_id: uuid.UUID) -> Watch:
    watch = await session.get(Watch, watch_id)
    if watch is None:
        raise HTTPException(status_code=404, detail={"code": "WATCH_NOT_FOUND"})
    return watch


@router.post("", response_model=WatchOut, status_code=201)
async def create_watch(payload: WatchCreate, session: SessionDep):
    watch = Watch(
        name=payload.name,
        question=payload.question,
        description=payload.description,
        sources=payload.sources,
        time_range=payload.time_range.model_dump(by_alias=True, mode="json"),
        schedule_json=payload.schedule.model_dump(mode="json"),
        budget_json=payload.budget.model_dump(mode="json"),
        status=WatchStatus.DRAFT.value,
    )
    session.add(watch)
    await session.commit()
    await session.refresh(watch)
    return watch_to_out(watch)


@router.get("")
async def list_watches(
    session: SessionDep,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    total = await session.scalar(select(func.count()).select_from(Watch))
    result = await session.scalars(
        select(Watch).order_by(Watch.created_at.desc()).limit(limit).offset(offset)
    )
    return {
        "items": [watch_to_out(watch).model_dump(mode="json") for watch in result],
        "total": total,
    }


@router.get("/{watch_id}", response_model=WatchOut)
async def get_watch(watch_id: uuid.UUID, session: SessionDep):
    return watch_to_out(await _get_watch(session, watch_id))


@router.patch("/{watch_id}", response_model=WatchOut)
async def patch_watch(
    watch_id: uuid.UUID,
    payload: WatchPatch,
    session: SessionDep,
):
    watch = await _get_watch(session, watch_id)
    if watch.status == WatchStatus.ARCHIVED.value:
        raise HTTPException(status_code=409, detail={"code": "WATCH_ARCHIVED"})
    if payload.name is not None:
        watch.name = payload.name
    if payload.question is not None:
        watch.question = payload.question
    if payload.description is not None:
        watch.description = payload.description
    if payload.time_range is not None:
        watch.time_range = payload.time_range.model_dump(by_alias=True, mode="json")
    if payload.schedule is not None:
        watch.schedule_json = payload.schedule.model_dump(mode="json")
    if payload.budget is not None:
        watch.budget_json = payload.budget.model_dump(mode="json")
    await session.commit()
    await session.refresh(watch)
    return watch_to_out(watch)


@router.delete("/{watch_id}", status_code=202)
async def archive_watch(watch_id: uuid.UUID, session: SessionDep):
    watch = await _get_watch(session, watch_id)
    watch.status = WatchStatus.ARCHIVED.value
    await session.commit()
    return {"status": watch.status}
