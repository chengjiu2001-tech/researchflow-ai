import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.db import get_session
from researchflow.enums import JobStatus, WatchStatus
from researchflow.jobs import enqueue_job
from researchflow.models import Job, PlanVersion, Watch
from researchflow.services.compiler import PlanDraft
from researchflow.services.pilot import PilotError, validate_pilot_request
from researchflow.services.plans import (
    ApprovalError,
    PlanError,
    activate_plan,
    create_plan_request,
    edit_plan,
    get_plan_by_version,
)

router = APIRouter(prefix="/watches", tags=["plans"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]
MISSING_CODES = {"WATCH_NOT_FOUND", "PLAN_NOT_FOUND"}


class ApproveRequest(BaseModel):
    apply_mode: Literal["FUTURE_ONLY", "RESCREEN_EXISTING", "REBUILD_BASELINE"] | None = None
    preview_id: str | None = None


def _error(code: str, status_code: int) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"code": code})


def _plan_error(exc: PlanError | ApprovalError | PilotError) -> JSONResponse:
    return _error(exc.code, 404 if exc.code in MISSING_CODES else 409)


def plan_out(plan: PlanVersion) -> dict:
    return {
        "id": str(plan.id),
        "version": plan.version,
        "status": plan.status,
        "plan": plan.plan_json,
        "validation": plan.validation_json,
        "pilot": plan.pilot_json,
        "approved_at": plan.approved_at.isoformat() if plan.approved_at else None,
    }


@router.post("/{watch_id}/plans", status_code=202)
async def request_plan(watch_id: uuid.UUID, session: SessionDep):
    try:
        plan = await create_plan_request(session, watch_id)
    except PlanError as exc:
        return _plan_error(exc)
    job = await enqueue_job(session, "generate_plan", {"plan_version_id": str(plan.id)})
    return {"plan_version": plan.version, "job_id": str(job.id)}


@router.get("/{watch_id}/plans/{version}")
async def get_plan(watch_id: uuid.UUID, version: int, session: SessionDep):
    try:
        plan = await get_plan_by_version(session, watch_id, version)
    except PlanError as exc:
        return _plan_error(exc)
    return plan_out(plan)


@router.patch("/{watch_id}/plans/{version}")
async def patch_plan(
    watch_id: uuid.UUID,
    version: int,
    draft: PlanDraft,
    session: SessionDep,
):
    try:
        plan = await edit_plan(session, watch_id, version, draft)
    except PlanError as exc:
        return _plan_error(exc)
    return plan_out(plan)


@router.post("/{watch_id}/plans/{version}/pilot", status_code=202)
async def request_pilot(watch_id: uuid.UUID, version: int, session: SessionDep):
    try:
        plan = await get_plan_by_version(session, watch_id, version)
    except PlanError as exc:
        return _plan_error(exc)
    watch = await session.get(Watch, watch_id)
    if watch is None:
        return _error("WATCH_NOT_FOUND", 404)
    try:
        await validate_pilot_request(session, plan, watch)
    except PilotError as exc:
        return _plan_error(exc)
    if (plan.pilot_json or {}).get("success"):
        return _error("PILOT_ALREADY_COMPLETED", 409)

    # Sequential duplicate guard: reuse an already queued/running pilot for
    # this plan version. Concurrent double-clicks may still race, but the
    # worker's no-op guard prevents a later run from replacing the evidence.
    existing_job = await session.scalar(
        select(Job)
        .where(
            Job.kind == "pilot_plan",
            Job.status.in_([JobStatus.PENDING.value, JobStatus.RUNNING.value]),
            Job.payload["plan_version_id"].astext == str(plan.id),
        )
        .order_by(Job.created_at.desc())
        .limit(1)
    )
    if existing_job is not None:
        return {"plan_version": plan.version, "job_id": str(existing_job.id)}
    job = await enqueue_job(session, "pilot_plan", {"plan_version_id": str(plan.id)})
    return {"plan_version": plan.version, "job_id": str(job.id)}


@router.post("/{watch_id}/plans/{version}/approve")
async def approve(
    watch_id: uuid.UUID,
    version: int,
    payload: ApproveRequest,
    session: SessionDep,
):
    try:
        plan = await get_plan_by_version(session, watch_id, version)
    except PlanError as exc:
        return _plan_error(exc)
    watch = await session.get(Watch, watch_id)
    if watch is None:
        return _error("WATCH_NOT_FOUND", 404)
    if watch.status == WatchStatus.ARCHIVED.value:
        return _error("WATCH_ARCHIVED", 409)
    try:
        schema = await activate_plan(session, watch, plan)
    except (PlanError, ApprovalError) as exc:
        return _plan_error(exc)
    return {
        "plan_version": plan.version,
        "status": plan.status,
        "schema_version": schema.version,
    }
