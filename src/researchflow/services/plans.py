import logging
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.enums import PlanStatus, SchemaStatus, WatchStatus
from researchflow.llm.gateway import (
    JsonGateway,
    LLMValidationError,
    record_model_call,
)
from researchflow.llm.plan_agent import PlanAgent
from researchflow.models import PlanVersion, SchemaVersion, Watch, utcnow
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


async def _lock_writable_watch(session: AsyncSession, watch_id: uuid.UUID) -> Watch:
    # Lock the watch before touching plan rows (watch -> plan lock order, as in
    # pilot and approval) and refresh any stale identity-map copy so a
    # concurrent archive or approval is never overwritten by a demotion write.
    # Use FOR NO KEY UPDATE (key_share=True), never plain FOR UPDATE: plan
    # generation holds a plan lock through the paid LLM call and then inserts a
    # model_calls row whose watch_id FK check takes FOR KEY SHARE on this
    # watch. Plain FOR UPDATE conflicts with that key share while this
    # transaction waits for the very plan lock generation holds, deadlocking a
    # paid generation. FOR NO KEY UPDATE is compatible with FOR KEY SHARE but
    # still conflicts with archive UPDATEs and competing writers.
    # Do not use this in generate_plan_for_version: that path already holds a
    # plan lock and taking a watch lock there would invert the lock order.
    watch = await session.scalar(
        select(Watch)
        .where(Watch.id == watch_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if watch is None:
        await session.rollback()
        raise PlanError("WATCH_NOT_FOUND")
    if watch.status == WatchStatus.ARCHIVED.value:
        await session.rollback()
        raise PlanError("WATCH_ARCHIVED")
    return watch


async def _lock_watch_plans(
    session: AsyncSession, watch_id: uuid.UUID
) -> list[PlanVersion]:
    # Lock the whole head chain in version order so a concurrent generation or
    # approval cannot fork the head while the replacement is being written.
    return list(
        await session.scalars(
            select(PlanVersion)
            .where(PlanVersion.watch_id == watch_id)
            .order_by(PlanVersion.version)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )


async def create_plan_request(session: AsyncSession, watch_id: uuid.UUID) -> PlanVersion:
    watch = await _lock_writable_watch(session, watch_id)
    plans = await _lock_watch_plans(session, watch_id)

    for old in plans:
        if old.status in (PlanStatus.DRAFT.value, PlanStatus.VALIDATED.value):
            old.status = PlanStatus.SUPERSEDED.value
    if watch.status == WatchStatus.PILOT_READY.value:
        # The new head has no pilot; a piloted watch is no longer ready.
        # ACTIVE is never demoted; the locked row decides, not a stale read.
        watch.status = WatchStatus.DRAFT.value

    version = max((old.version for old in plans), default=0) + 1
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
    try:
        drafted = await agent.draft(watch, feedback=feedback)
    except LLMValidationError as exc:
        # The gateway already paid for this call, but raised before a parsed
        # DraftedPlan existed. Release the plan lock, then record the call in
        # a fresh transaction without inventing a validation result.
        watch_uuid = watch.id
        llm_result = exc.result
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
            logger.exception(
                "failed to record model call for an invalid plan response"
            )
            try:
                await session.rollback()
            except Exception:
                logger.exception("failed to roll back session after ledger failure")
        raise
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
    # Hold the watch lock before reading or touching plan rows so concurrent
    # archive/approval states are observed under the lock and never overwritten.
    watch = await _lock_writable_watch(session, watch_id)
    plans = await _lock_watch_plans(session, watch_id)
    current = next((plan for plan in plans if plan.version == version), None)
    if current is None:
        await session.rollback()
        raise PlanError("PLAN_NOT_FOUND")
    if current.status == PlanStatus.ACTIVE.value:
        await session.rollback()
        raise PlanError("ACTIVE_PLAN_CANNOT_BE_EDITED")
    latest = plans[-1].version if plans else None
    if latest is None or version != latest:
        await session.rollback()
        raise PlanError("PLAN_VERSION_STALE")

    validation = compile_plan(draft, set(watch.sources))
    for other in plans:
        if other.status in (PlanStatus.DRAFT.value, PlanStatus.VALIDATED.value):
            other.status = PlanStatus.SUPERSEDED.value
    if watch.status == WatchStatus.PILOT_READY.value:
        # The replacement head has no pilot; an ACTIVE watch is not demoted,
        # and the locked status decides rather than a stale in-memory read.
        watch.status = WatchStatus.DRAFT.value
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


class ApprovalError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def activate_plan(
    session: AsyncSession,
    watch: Watch,
    plan: PlanVersion,
) -> SchemaVersion:
    # Ignore the caller's possibly stale Watch/Plan objects for all decisions.
    # Lock both rows (watch first, then plan, matching the pilot lock order) and
    # hold them through commit so a concurrent archive cannot be overwritten.
    watch_id = watch.id
    plan_id = plan.id
    locked_watch = await session.scalar(
        select(Watch)
        .where(Watch.id == watch_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if locked_watch is None:
        await session.rollback()
        raise ApprovalError("WATCH_NOT_FOUND")
    locked_plan = await session.scalar(
        select(PlanVersion)
        .where(PlanVersion.id == plan_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_plan is None or locked_plan.watch_id != locked_watch.id:
        await session.rollback()
        raise ApprovalError("PLAN_NOT_FOUND")

    # Check lifecycle state before any validation or mutation so an archived
    # watch can never activate a plan, even from a stale in-flight request.
    if locked_watch.status == WatchStatus.ARCHIVED.value:
        await session.rollback()
        raise ApprovalError("WATCH_ARCHIVED")
    # Only the head may be approved. Approving an older validated version
    # would fork the active head while a newer replacement already exists.
    latest_version = await session.scalar(
        select(func.max(PlanVersion.version)).where(
            PlanVersion.watch_id == locked_watch.id
        )
    )
    if latest_version is None or locked_plan.version != latest_version:
        await session.rollback()
        raise ApprovalError("PLAN_VERSION_STALE")
    if locked_plan.status != PlanStatus.VALIDATED.value:
        await session.rollback()
        raise ApprovalError("PLAN_NOT_VALIDATED")
    if not (locked_plan.validation_json or {}).get("valid"):
        await session.rollback()
        raise ApprovalError("PLAN_NOT_VALIDATED")
    if not (locked_plan.pilot_json or {}).get("success"):
        await session.rollback()
        raise ApprovalError("PILOT_REQUIRED")
    if locked_watch.current_dataset_version_id is not None:
        # Phase 2 will implement impact-preview and apply_mode.
        await session.rollback()
        raise ApprovalError("IMPACT_PREVIEW_REQUIRED")

    if locked_watch.active_plan_version_id:
        previous_plan = await session.get(
            PlanVersion, locked_watch.active_plan_version_id
        )
        if previous_plan is not None:
            previous_plan.status = PlanStatus.SUPERSEDED.value
    if locked_watch.active_schema_version_id:
        previous_schema = await session.get(
            SchemaVersion, locked_watch.active_schema_version_id
        )
        if previous_schema is not None:
            previous_schema.status = SchemaStatus.SUPERSEDED.value
    await session.flush()

    next_schema_version = (
        await session.scalar(
            select(func.coalesce(func.max(SchemaVersion.version), 0)).where(
                SchemaVersion.watch_id == locked_watch.id
            )
        )
        or 0
    ) + 1
    schema = SchemaVersion(
        watch_id=locked_watch.id,
        version=next_schema_version,
        fields_json=locked_plan.plan_json.get("field_schema", []),
        status=SchemaStatus.ACTIVE.value,
        activated_at=utcnow(),
    )
    session.add(schema)
    await session.flush()
    locked_plan.status = PlanStatus.ACTIVE.value
    locked_plan.approved_at = utcnow()
    locked_watch.active_plan_version_id = locked_plan.id
    locked_watch.active_schema_version_id = schema.id
    # Approval is not a resume: preserve PAUSED. ARCHIVED was rejected above.
    if locked_watch.status in (
        WatchStatus.DRAFT.value,
        WatchStatus.PILOT_READY.value,
    ):
        locked_watch.status = WatchStatus.ACTIVE.value
    await session.commit()
    return schema
