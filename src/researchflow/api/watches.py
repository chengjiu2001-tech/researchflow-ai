import re
import uuid
from datetime import date
from typing import Annotated, Any, Literal, Self

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.db import get_session
from researchflow.enums import WatchStatus
from researchflow.models import Watch

router = APIRouter(prefix="/watches", tags=["watches"])
ALLOWED_SOURCES = {"openalex", "arxiv"}
SessionDep = Annotated[AsyncSession, Depends(get_session)]

DAY_PATTERN = re.compile(r"^(?:MON|TUE|WED|THU|FRI|SAT|SUN|[1-9]|[12][0-9]|3[01])$")
TIME_PATTERN = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


class TimeRange(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    from_: date | None = Field(default=None, alias="from")
    to: date | None = None

    @model_validator(mode="after")
    def from_not_after_to(self) -> Self:
        if self.from_ is not None and self.to is not None and self.from_ > self.to:
            raise ValueError("time_range.from must not be after time_range.to")
        return self


class Schedule(BaseModel):
    frequency: Literal["daily", "weekly", "monthly"] = "weekly"
    day: str = "SUN"
    time: str = "20:00"
    timezone: Literal["Asia/Shanghai"] = "Asia/Shanghai"
    catch_up: bool = False

    @field_validator("day")
    @classmethod
    def valid_day(cls, value: str) -> str:
        normalized = value.upper()
        if not DAY_PATTERN.fullmatch(normalized):
            raise ValueError("day must be a weekday (MON..SUN) or day of month (1..31)")
        return normalized

    @field_validator("time")
    @classmethod
    def valid_time(cls, value: str) -> str:
        if not TIME_PATTERN.fullmatch(value):
            raise ValueError("time must use 24-hour HH:MM format")
        return value


class Budget(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    weekly_usd: float = Field(default=3.0, ge=0)
    baseline_usd: float = Field(default=10.0, ge=0)
    hard_stop: bool = True


def _strip_required_text(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be blank")
        return stripped
    return value


class WatchCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    question: str = Field(min_length=3)
    description: str = ""
    sources: list[Literal["openalex", "arxiv"]]
    time_range: TimeRange = Field(default_factory=TimeRange)
    schedule: Schedule = Field(default_factory=Schedule)
    budget: Budget = Field(default_factory=Budget)

    @field_validator("name", "question", mode="before")
    @classmethod
    def non_blank_text(cls, value: Any) -> Any:
        return _strip_required_text(value)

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

    @field_validator("name", "question", mode="before")
    @classmethod
    def non_blank_text(cls, value: Any) -> Any:
        return _strip_required_text(value)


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


def _merge_patch(
    existing: dict[str, Any] | None,
    patch: BaseModel,
    *,
    by_alias: bool = False,
) -> dict[str, Any]:
    merged = dict(existing or {})
    merged.update(patch.model_dump(exclude_unset=True, by_alias=by_alias, mode="json"))
    return merged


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
        merged_time_range = _merge_patch(watch.time_range, payload.time_range, by_alias=True)
        try:
            time_range = TimeRange.model_validate(merged_time_range)
        except ValidationError:
            raise HTTPException(
                status_code=422, detail={"code": "INVALID_TIME_RANGE"}
            ) from None
        watch.time_range = time_range.model_dump(by_alias=True, mode="json")
    if payload.schedule is not None:
        watch.schedule_json = _merge_patch(watch.schedule_json, payload.schedule)
    if payload.budget is not None:
        watch.budget_json = _merge_patch(watch.budget_json, payload.budget)
    await session.commit()
    await session.refresh(watch)
    return watch_to_out(watch)


@router.delete("/{watch_id}", status_code=202)
async def archive_watch(watch_id: uuid.UUID, session: SessionDep):
    watch = await _get_watch(session, watch_id)
    watch.status = WatchStatus.ARCHIVED.value
    await session.commit()
    return {"status": watch.status}
