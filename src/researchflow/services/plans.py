import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.enums import PlanStatus, WatchStatus
from researchflow.llm.gateway import JsonGateway, record_model_call
from researchflow.llm.plan_agent import PlanAgent
from researchflow.models import PlanVersion, Watch
from researchflow.services.compiler import PlanDraft, compile_plan


class PlanError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def create_plan_request(session: AsyncSession, watch_id: uuid.UUID) -> PlanVersion:
    watch = await session.get(Watch, watch_id)
    if watch is None:
        raise PlanError("WATCH_NOT_FOUND")
    if watch.status == WatchStatus.ARCHIVED.value:
        raise PlanError("WATCH_ARCHIVED")

    existing = await session.scalars(
        select(PlanVersion).where(
            PlanVersion.watch_id == watch_id,
            PlanVersion.status.in_([PlanStatus.DRAFT.value, PlanStatus.VALIDATED.value]),
        )
    )
    for old in existing:
        old.status = PlanStatus.SUPERSEDED.value

    version = (
        await session.scalar(
            select(func.coalesce(func.max(PlanVersion.version), 0)).where(
                PlanVersion.watch_id == watch_id
            )
        )
        or 0
    ) + 1
    plan = PlanVersion(
        watch_id=watch_id,
        version=version,
        status=PlanStatus.DRAFT.value,
        plan_json={},
        validation_json={},
        pilot_json={},
        impact_preview_json={},
    )
    session.add(plan)
    await session.commit()
    await session.refresh(plan)
    return plan


async def generate_plan_for_version(
    session: AsyncSession,
    plan_version_id: uuid.UUID,
    gateway: JsonGateway,
    *,
    feedback: str | None = None,
    model: str = "deepseek-v4-pro",
) -> PlanVersion:
    plan = await session.get(PlanVersion, plan_version_id)
    if plan is None:
        raise PlanError("PLAN_NOT_FOUND")
    if plan.status != PlanStatus.DRAFT.value:
        raise PlanError("PLAN_NOT_DRAFT")
    watch = await session.get(Watch, plan.watch_id)
    if watch is None:
        raise PlanError("WATCH_NOT_FOUND")

    drafted = await PlanAgent(gateway, model=model).draft(watch, feedback=feedback)
    validation = compile_plan(drafted.draft, set(watch.sources))
    plan.plan_json = drafted.draft.model_dump(mode="json", by_alias=True)
    plan.validation_json = validation.model_dump(mode="json")
    plan.status = (
        PlanStatus.VALIDATED.value if validation.valid else PlanStatus.DRAFT.value
    )
    await record_model_call(
        session,
        drafted.llm_result,
        watch_id=watch.id,
        run_id=None,
        stage="PLAN",
        agent="plan",
        prompt_version="plan.v1",
    )
    await session.commit()
    await session.refresh(plan)
    return plan


async def get_plan_by_version(
    session: AsyncSession, watch_id: uuid.UUID, version: int
) -> PlanVersion:
    plan = await session.scalar(
        select(PlanVersion).where(
            PlanVersion.watch_id == watch_id, PlanVersion.version == version
        )
    )
    if plan is None:
        raise PlanError("PLAN_NOT_FOUND")
    return plan


async def edit_plan(
    session: AsyncSession,
    watch_id: uuid.UUID,
    version: int,
    draft: PlanDraft,
) -> PlanVersion:
    current = await get_plan_by_version(session, watch_id, version)
    if current.status == PlanStatus.ACTIVE.value:
        raise PlanError("ACTIVE_PLAN_CANNOT_BE_EDITED")
    watch = await session.get(Watch, watch_id)
    if watch is None:
        raise PlanError("WATCH_NOT_FOUND")

    next_version = (
        await session.scalar(
            select(func.coalesce(func.max(PlanVersion.version), 0)).where(
                PlanVersion.watch_id == watch_id
            )
        )
        or 0
    ) + 1
    validation = compile_plan(draft, set(watch.sources))
    new_plan = PlanVersion(
        watch_id=watch_id,
        version=next_version,
        status=(
            PlanStatus.VALIDATED.value if validation.valid else PlanStatus.DRAFT.value
        ),
        plan_json=draft.model_dump(mode="json", by_alias=True),
        validation_json=validation.model_dump(mode="json"),
        pilot_json={},
        impact_preview_json={},
    )
    current.status = PlanStatus.SUPERSEDED.value
    session.add(new_plan)
    await session.commit()
    await session.refresh(new_plan)
    return new_plan
