import logging
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.enums import PlanStatus, WatchStatus
from researchflow.llm.gateway import JsonGateway, record_model_call
from researchflow.llm.plan_agent import PlanAgent
from researchflow.models import PlanVersion, Watch
from researchflow.services.compiler import PlanDraft, compile_plan

logger = logging.getLogger(__name__)


class PlanError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def _get_writable_watch(session: AsyncSession, watch_id: uuid.UUID) -> Watch:
    watch = await session.get(Watch, watch_id)
    if watch is None:
        raise PlanError("WATCH_NOT_FOUND")
    if watch.status == WatchStatus.ARCHIVED.value:
        raise PlanError("WATCH_ARCHIVED")
    return watch


async def create_plan_request(session: AsyncSession, watch_id: uuid.UUID) -> PlanVersion:
    await _get_writable_watch(session, watch_id)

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
    # Lock the plan row through commit so a concurrent generation for the same
    # plan cannot make a second paid call. populate_existing makes the DRAFT
    # re-check observe the committed state after the lock is acquired.
    plan = await session.scalar(
        select(PlanVersion)
        .where(PlanVersion.id == plan_version_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if plan is None:
        raise PlanError("PLAN_NOT_FOUND")
    if plan.status != PlanStatus.DRAFT.value:
        await session.rollback()
        raise PlanError("PLAN_NOT_DRAFT")
    try:
        watch = await _get_writable_watch(session, plan.watch_id)
    except PlanError:
        await session.rollback()
        raise

    agent = PlanAgent(gateway, model=model)
    drafted = await agent.draft(watch, feedback=feedback)
    try:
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
            prompt_version=agent.prompt_version,
        )
        await session.commit()
    except Exception:
        # The paid call already happened, so account for it even if a later
        # step fails. Capture identity before rollback expires the instances.
        watch_uuid = watch.id
        llm_result = drafted.llm_result
        prompt_version = agent.prompt_version
        try:
            await session.rollback()
            await record_model_call(
                session,
                llm_result,
                watch_id=watch_uuid,
                run_id=None,
                stage="PLAN",
                agent="plan",
                prompt_version=prompt_version,
            )
            await session.commit()
        except Exception:
            # Best effort only; never replace the original failure with a
            # ledger or cleanup error.
            logger.exception(
                "failed to record model call for a completed plan generation"
            )
            try:
                await session.rollback()
            except Exception:
                logger.exception("failed to roll back session after ledger failure")
        raise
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
    watch = await _get_writable_watch(session, watch_id)
    latest = await session.scalar(
        select(func.max(PlanVersion.version)).where(PlanVersion.watch_id == watch_id)
    )
    if latest is None or version != latest:
        raise PlanError("PLAN_VERSION_STALE")

    validation = compile_plan(draft, set(watch.sources))
    others = await session.scalars(
        select(PlanVersion).where(
            PlanVersion.watch_id == watch_id,
            PlanVersion.status.in_([PlanStatus.DRAFT.value, PlanStatus.VALIDATED.value]),
        )
    )
    for other in others:
        other.status = PlanStatus.SUPERSEDED.value
    new_plan = PlanVersion(
        watch_id=watch_id,
        version=latest + 1,
        status=(
            PlanStatus.VALIDATED.value if validation.valid else PlanStatus.DRAFT.value
        ),
        plan_json=draft.model_dump(mode="json", by_alias=True),
        validation_json=validation.model_dump(mode="json"),
        pilot_json={},
        impact_preview_json={},
    )
    session.add(new_plan)
    await session.commit()
    await session.refresh(new_plan)
    return new_plan
