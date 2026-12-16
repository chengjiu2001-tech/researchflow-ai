import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.api.deps import get_services
from researchflow.db import get_session
from researchflow.enums import JobStatus, WatchStatus
from researchflow.jobs import enqueue_job
from researchflow.llm.screen_agent import SCREEN_PROMPT_VERSION
from researchflow.models import Job, PlanVersion, Run, Watch
from researchflow.runtime import Services
from researchflow.services.budget import BudgetExceeded
from researchflow.services.compiler import PlanDraft
from researchflow.services.pilot import PilotError, validate_pilot_request
from researchflow.services.plans import (
    ApprovalError,
    PlanError,
    activate_plan,
    create_plan_request,
    edit_plan,
    get_plan_by_version,
    preview_plan_change,
)

router = APIRouter(prefix="/watches", tags=["plans"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]
ServicesDep = Annotated[Services, Depends(get_services)]
MISSING_CODES = {"WATCH_NOT_FOUND", "PLAN_NOT_FOUND"}


class ApproveRequest(BaseModel):
    apply_mode: Literal["FUTURE_ONLY", "RESCREEN_EXISTING", "REBUILD_BASELINE"] | None = None
    preview_id: str | None = None


def _error(
    code: str,
    status_code: int,
    *,
    message: str | None = None,
    details: dict | None = None,
) -> JSONResponse:
    content: dict = {"code": code}
    if message is not None:
        content["message"] = message
    if details:
        content.update(details)
    return JSONResponse(status_code=status_code, content=content)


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
        "impact_preview": plan.impact_preview_json,
        "approved_at": plan.approved_at.isoformat() if plan.approved_at else None,
    }


@router.post("/{watch_id}/plans", status_code=202)
async def request_plan(
    watch_id: uuid.UUID,
    session: SessionDep,
    services: ServicesDep,
):
    try:
        plan = await create_plan_request(
            session, watch_id, settings=services.settings
        )
    except PlanError as exc:
        return _plan_error(exc)
    except BudgetExceeded as exc:
        return _error(
            exc.code,
            409,
            message=exc.message,
            details=exc.details,
        )
    job = await session.scalar(
        select(Job)
        .where(
            Job.kind == "generate_plan",
            Job.payload["plan_version_id"].astext == str(plan.id),
        )
        .order_by(Job.created_at.desc())
        .limit(1)
    )
    if job is None:
        return _error("PLAN_JOB_MISSING", 500)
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


@router.post("/{watch_id}/plans/{version}/impact-preview")
async def create_plan_impact_preview(
    watch_id: uuid.UUID,
    version: int,
    session: SessionDep,
    services: ServicesDep,
):
    try:
        plan = await get_plan_by_version(session, watch_id, version)
    except PlanError as exc:
        return _plan_error(exc)
    watch = await session.get(Watch, watch_id)
    if watch is None:
        return _error("WATCH_NOT_FOUND", 404)
    try:
        preview = await preview_plan_change(
            session,
            watch,
            plan,
            batch_size=services.settings.screening_batch_size,
        )
    except PlanError as exc:
        return _plan_error(exc)
    return {"plan_version": plan.version, "impact_preview": preview}


@router.post("/{watch_id}/plans/{version}/approve")
async def approve(
    watch_id: uuid.UUID,
    version: int,
    payload: ApproveRequest,
    session: SessionDep,
    services: ServicesDep,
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
        schema = await activate_plan(
            session,
            watch,
            plan,
            apply_mode=payload.apply_mode,
            preview_id=payload.preview_id,
            overlap_days=services.settings.delta_overlap_days,
            screen_model=services.settings.deepseek_flash_model,
            screen_prompt_version=SCREEN_PROMPT_VERSION,
            settings=services.settings,
        )
    except (PlanError, ApprovalError) as exc:
        return _plan_error(exc)
    except BudgetExceeded as exc:
        return _error(
            exc.code,
            409,
            message=exc.message,
            details=exc.details,
        )

    run = None
    if payload.apply_mode in {"RESCREEN_EXISTING", "REBUILD_BASELINE"}:
        run = await session.scalar(
            select(Run).where(
                Run.watch_id == watch_id,
                Run.idempotency_key
                == f"apply:{plan.id}:{payload.apply_mode}",
            )
        )
    return {
        "plan_version": plan.version,
        "status": plan.status,
        "schema_version": schema.version,
        "run_id": str(run.id) if run is not None else None,
        "run_mode": run.mode if run is not None else None,
    }
