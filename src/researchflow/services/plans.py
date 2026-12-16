import logging
import uuid
from decimal import Decimal, InvalidOperation

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.config import Settings
from researchflow.enums import (
    DecisionSource,
    PlanStatus,
    RunMode,
    SchemaStatus,
    WatchStatus,
)
from researchflow.llm.gateway import (
    JsonGateway,
    LLMValidationError,
    record_model_call,
)
from researchflow.llm.plan_agent import MAX_RESEARCH_BRIEF_CHARS, PlanAgent
from researchflow.llm.screen_agent import SCREEN_MODEL, SCREEN_PROMPT_VERSION
from researchflow.models import (
    Job,
    PlanVersion,
    Run,
    RunStage,
    SchemaVersion,
    Watch,
    WatchPaper,
    utcnow,
)
from researchflow.services.budget import (
    BudgetExceeded,
    acquire_budget_lock,
    build_budget_snapshot,
    ensure_within_budget,
)
from researchflow.services.checkpoints import (
    reset_checkpoints_for_plan,
    today_utc,
)
from researchflow.services.compiler import PlanDraft, compile_plan
from researchflow.services.impact import (
    APPLY_MODES,
    build_plan_impact_preview,
    live_decision_counts,
    preview_is_fresh,
)
from researchflow.services.runs import (
    DEFAULT_BASELINE_BUDGET_USD,
    RUN_STAGE_NAMES,
)
from researchflow.state import TERMINAL_RUN_STATUSES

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


def _normalize_research_brief(value: str | None) -> str | None:
    brief = (value or "").strip()
    if len(brief) > MAX_RESEARCH_BRIEF_CHARS:
        raise PlanError("RESEARCH_BRIEF_TOO_LONG")
    return brief or None


async def create_plan_request(
    session: AsyncSession,
    watch_id: uuid.UUID,
    *,
    settings: Settings | None = None,
    research_brief: str | None = None,
) -> PlanVersion:
    brief = _normalize_research_brief(research_brief)
    if settings is not None:
        await acquire_budget_lock(session)
    watch = await _lock_writable_watch(session, watch_id)
    plans = await _lock_watch_plans(session, watch_id)

    if settings is not None:
        snapshot = await build_budget_snapshot(session, settings)
        try:
            ensure_within_budget(
                snapshot,
                settings.plan_generation_reserve_usd,
                source="plan_request",
            )
        except BudgetExceeded:
            await session.rollback()
            raise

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
    await session.flush()
    payload = {"plan_version_id": str(plan.id)}
    if brief:
        payload["research_brief"] = brief
    session.add(Job(kind="generate_plan", payload=payload))
    await session.commit()
    await session.refresh(plan)
    return plan


async def generate_plan_for_version(
    session: AsyncSession,
    plan_version_id: uuid.UUID,
    gateway: JsonGateway,
    *,
    feedback: str | None = None,
    research_brief: str | None = None,
    model: str = "deepseek-v4-pro",
) -> PlanVersion:
    brief = _normalize_research_brief(research_brief)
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
        drafted = await agent.draft(
            watch, feedback=feedback, research_brief=brief
        )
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
    *,
    allow_active: bool = False,
) -> PlanVersion:
    # Hold the watch lock before reading or touching plan rows so concurrent
    # archive/approval states are observed under the lock and never overwritten.
    watch = await _lock_writable_watch(session, watch_id)
    plans = await _lock_watch_plans(session, watch_id)
    current = next((plan for plan in plans if plan.version == version), None)
    if current is None:
        await session.rollback()
        raise PlanError("PLAN_NOT_FOUND")
    if current.status == PlanStatus.ACTIVE.value and not allow_active:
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


async def preview_plan_change(
    session: AsyncSession,
    watch: Watch,
    plan: PlanVersion,
    *,
    batch_size: int,
) -> dict:
    if watch.status == WatchStatus.ARCHIVED.value:
        raise PlanError("WATCH_ARCHIVED")
    if plan.watch_id != watch.id:
        raise PlanError("PLAN_NOT_FOUND")
    latest_version = await session.scalar(
        select(func.max(PlanVersion.version)).where(
            PlanVersion.watch_id == watch.id
        )
    )
    if latest_version is None or plan.version != latest_version:
        raise PlanError("PLAN_VERSION_STALE")
    if plan.status != PlanStatus.VALIDATED.value:
        raise PlanError("PLAN_NOT_VALIDATED")
    if not (plan.validation_json or {}).get("valid"):
        raise PlanError("PLAN_NOT_VALIDATED")
    return await build_plan_impact_preview(
        session, watch, plan, batch_size=batch_size
    )


def _resolve_followup_budget(raw: object) -> Decimal:
    try:
        budget = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ApprovalError("INVALID_BUDGET") from exc
    if not budget.is_finite() or budget < 0:
        raise ApprovalError("INVALID_BUDGET")
    return budget


def _requested_followup_budget(
    watch: Watch,
    *,
    apply_mode: str,
    auto_paper_ids: list[uuid.UUID],
) -> Decimal | None:
    if apply_mode == "FUTURE_ONLY":
        return None
    if apply_mode == "RESCREEN_EXISTING":
        if not auto_paper_ids:
            return None
        budget_key = "rescreen_usd"
    else:
        budget_key = "baseline_usd"
    budget_config = watch.budget_json or {}
    raw_budget = budget_config.get(
        budget_key, DEFAULT_BASELINE_BUDGET_USD
    )
    return _resolve_followup_budget(raw_budget)


async def _validate_apply_request(
    session: AsyncSession,
    watch: Watch,
    plan: PlanVersion,
    *,
    apply_mode: str | None,
    preview_id: str | None,
) -> None:
    if apply_mode not in APPLY_MODES:
        await session.rollback()
        raise ApprovalError(
            "IMPACT_PREVIEW_REQUIRED" if apply_mode is None else "UNSUPPORTED_APPLY_MODE"
        )
    if not preview_id:
        await session.rollback()
        raise ApprovalError("IMPACT_PREVIEW_REQUIRED")

    preview = plan.impact_preview_json or {}
    if preview.get("preview_id") != preview_id:
        await session.rollback()
        raise ApprovalError("IMPACT_PREVIEW_STALE")
    if preview.get("plan_version_id") != str(plan.id) or not preview_is_fresh(
        preview
    ):
        await session.rollback()
        raise ApprovalError("IMPACT_PREVIEW_STALE")

    current = await live_decision_counts(session, watch.id)
    expected_counts = {
        "total": current["total"],
        "auto": current["auto"],
        "human": current["human"],
    }
    if (
        preview.get("counts") != expected_counts
        or preview.get("status_counts") != current["status_counts"]
    ):
        await session.rollback()
        raise ApprovalError("IMPACT_PREVIEW_STALE")


async def _create_followup_run(
    session: AsyncSession,
    watch: Watch,
    plan: PlanVersion,
    schema: SchemaVersion,
    *,
    apply_mode: str,
    auto_paper_ids: list[uuid.UUID],
    budget: Decimal,
    screen_model: str,
    screen_prompt_version: str,
) -> Run | None:
    if apply_mode == "FUTURE_ONLY":
        return None
    if apply_mode == "RESCREEN_EXISTING":
        if not auto_paper_ids:
            return None
        mode = RunMode.BACKFILL.value
        backfill_kind = "SCREENING"
        target_paper_ids = [str(paper_id) for paper_id in auto_paper_ids]
    else:
        mode = RunMode.BASELINE.value
        backfill_kind = None
        target_paper_ids = []

    run = Run(
        watch_id=watch.id,
        mode=mode,
        backfill_kind=backfill_kind,
        target_paper_ids=target_paper_ids,
        trigger_type="MANUAL",
        plan_version_id=plan.id,
        schema_version_id=schema.id,
        budget_limit_usd=budget,
        snapshot_json={
            "plan": plan.plan_json,
            "schema": schema.fields_json,
            "models": {"screen": screen_model},
            "prompts": {"screen": screen_prompt_version},
            "apply_mode": apply_mode,
        },
        idempotency_key=f"apply:{plan.id}:{apply_mode}",
    )
    session.add(run)
    await session.flush()
    for stage_name in RUN_STAGE_NAMES:
        session.add(RunStage(run_id=run.id, stage=stage_name))
    session.add(
        Job(
            kind="execute_baseline",
            payload={"run_id": str(run.id)},
            max_attempts=1,
        )
    )
    return run


async def activate_plan(
    session: AsyncSession,
    watch: Watch,
    plan: PlanVersion,
    *,
    apply_mode: str | None = None,
    preview_id: str | None = None,
    overlap_days: int = 14,
    screen_model: str = SCREEN_MODEL,
    screen_prompt_version: str = SCREEN_PROMPT_VERSION,
    settings: Settings | None = None,
) -> SchemaVersion:
    if settings is not None:
        await acquire_budget_lock(session)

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

    followup_budget: Decimal | None = None
    has_dataset = locked_watch.current_dataset_version_id is not None
    auto_paper_ids: list[uuid.UUID] = []
    if has_dataset:
        await _validate_apply_request(
            session,
            locked_watch,
            locked_plan,
            apply_mode=apply_mode,
            preview_id=preview_id,
        )
        active_run = await session.scalar(
            select(Run).where(
                Run.watch_id == locked_watch.id,
                Run.status.not_in(TERMINAL_RUN_STATUSES),
            )
        )
        if active_run is not None:
            await session.rollback()
            raise ApprovalError("RUN_IN_PROGRESS")
        auto_paper_ids = list(
            await session.scalars(
                select(WatchPaper.paper_id).where(
                    WatchPaper.watch_id == locked_watch.id,
                    WatchPaper.decision_source
                    != DecisionSource.HUMAN.value,
                )
            )
        )
        try:
            followup_budget = _requested_followup_budget(
                locked_watch,
                apply_mode=apply_mode or "FUTURE_ONLY",
                auto_paper_ids=auto_paper_ids,
            )
        except ApprovalError:
            await session.rollback()
            raise
        if settings is not None and followup_budget is not None:
            snapshot = await build_budget_snapshot(session, settings)
            try:
                ensure_within_budget(
                    snapshot, followup_budget, source="plan_approval"
                )
            except BudgetExceeded:
                await session.rollback()
                raise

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

    if has_dataset:
        draft = PlanDraft.model_validate(locked_plan.plan_json)
        boundary = today_utc()
        if draft.time_range.to is not None and draft.time_range.to < boundary:
            boundary = draft.time_range.to
        await reset_checkpoints_for_plan(
            session,
            locked_watch,
            locked_plan,
            overlap_days=max(0, overlap_days),
            high_watermark=boundary,
        )
        if followup_budget is not None:
            await _create_followup_run(
                session,
                locked_watch,
                locked_plan,
                schema,
                apply_mode=apply_mode or "FUTURE_ONLY",
                auto_paper_ids=auto_paper_ids,
                budget=followup_budget,
                screen_model=screen_model,
                screen_prompt_version=screen_prompt_version,
            )

    await session.commit()
    return schema
