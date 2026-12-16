import uuid
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.api.deps import get_services
from researchflow.db import get_session
from researchflow.llm.screen_agent import SCREEN_PROMPT_VERSION
from researchflow.models import Run, Watch
from researchflow.runtime import Services
from researchflow.services.budget import BudgetExceeded
from researchflow.services.runs import (
    RunError,
    create_baseline_run,
    create_delta_run,
)

router = APIRouter(tags=["runs"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]
ServicesDep = Annotated[Services, Depends(get_services)]
MISSING_CODES = {"WATCH_NOT_FOUND", "RUN_NOT_FOUND"}


class RunCreate(BaseModel):
    mode: Literal["BASELINE", "DELTA"] = "BASELINE"
    budget_limit_usd: Decimal | None = Field(default=None, ge=0, le=100)
    idempotency_key: str | None = Field(default=None, max_length=200)


def run_out(run: Run) -> dict:
    return {
        "id": str(run.id),
        "watch_id": str(run.watch_id),
        "mode": run.mode,
        "trigger_type": run.trigger_type,
        "status": run.status,
        "plan_version_id": str(run.plan_version_id),
        "dataset_version_id": str(run.dataset_version_id) if run.dataset_version_id else None,
        "budget_limit_usd": float(run.budget_limit_usd),
        "actual_cost_usd": float(run.actual_cost_usd),
        "warnings": run.warnings_json,
        "created_at": run.created_at.isoformat(),
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
    }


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


def _run_error(exc: RunError) -> JSONResponse:
    return _error(exc.code, 404 if exc.code in MISSING_CODES else 409)


@router.post("/watches/{watch_id}/runs", status_code=202)
async def create_run(
    watch_id: uuid.UUID,
    payload: RunCreate,
    session: SessionDep,
    services: ServicesDep,
):
    watch = await session.get(Watch, watch_id)
    if watch is None:
        return _error("WATCH_NOT_FOUND", 404)
    try:
        factory = (
            create_delta_run if payload.mode == "DELTA" else create_baseline_run
        )
        run = await factory(
            session,
            watch,
            budget_limit_usd=payload.budget_limit_usd,
            idempotency_key=payload.idempotency_key,
            screen_model=services.settings.deepseek_flash_model,
            screen_prompt_version=SCREEN_PROMPT_VERSION,
            settings=services.settings,
        )
    except RunError as exc:
        return _run_error(exc)
    except BudgetExceeded as exc:
        return _error(
            exc.code,
            409,
            message=exc.message,
            details=exc.details,
        )
    return run_out(run)


@router.get("/watches/{watch_id}/runs")
async def list_runs(
    watch_id: uuid.UUID,
    session: SessionDep,
):
    watch = await session.get(Watch, watch_id)
    if watch is None:
        return _error("WATCH_NOT_FOUND", 404)
    runs = (
        await session.scalars(
            select(Run)
            .where(Run.watch_id == watch_id)
            .order_by(Run.created_at.desc())
            .limit(50)
        )
    ).all()
    return [run_out(run) for run in runs]


@router.get("/runs/{run_id}")
async def get_run(
    run_id: uuid.UUID,
    session: SessionDep,
):
    run = await session.get(Run, run_id)
    if run is None:
        return _error("RUN_NOT_FOUND", 404)
    return run_out(run)
