import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.enums import (
    ConfidenceBand,
    Decision,
    DecisionSource,
    ScreeningStatus,
)
from researchflow.models import (
    PlanVersion,
    Run,
    ScreeningDecision,
    Watch,
    WatchPaper,
)

REVIEWABLE_STATUSES = {
    ScreeningStatus.INCLUDED.value,
    ScreeningStatus.EXCLUDED.value,
}


class ReviewError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(slots=True)
class HumanReviewResult:
    paper_id: uuid.UUID
    watch_paper_id: uuid.UUID
    previous_status: str
    status: str
    decision_id: uuid.UUID


async def review_borderline_paper(
    session: AsyncSession,
    *,
    watch_id: uuid.UUID,
    paper_id: uuid.UUID,
    decision: str,
    note: str = "",
) -> HumanReviewResult:
    """Apply a human decision to a borderline watch paper and keep an audit row."""
    if decision not in REVIEWABLE_STATUSES:
        raise ReviewError(
            "INVALID_REVIEW_DECISION",
            "人工审核结论必须是 INCLUDED 或 EXCLUDED",
            status_code=422,
        )

    watch = await session.get(Watch, watch_id)
    if watch is None:
        raise ReviewError("WATCH_NOT_FOUND", "watch not found", status_code=404)

    watch_paper = await session.scalar(
        select(WatchPaper)
        .where(
            WatchPaper.watch_id == watch_id,
            WatchPaper.paper_id == paper_id,
        )
        .with_for_update()
    )
    if watch_paper is None:
        raise ReviewError(
            "PAPER_NOT_IN_WATCH",
            "paper is not part of this watch",
            status_code=404,
        )
    if watch_paper.inclusion_status != ScreeningStatus.BORDERLINE.value:
        raise ReviewError(
            "PAPER_NOT_BORDERLINE",
            "only borderline papers can be reviewed",
        )

    screening_context = await session.scalar(
        select(ScreeningDecision)
        .where(ScreeningDecision.watch_paper_id == watch_paper.id)
        .order_by(ScreeningDecision.created_at.desc(), ScreeningDecision.id.desc())
        .limit(1)
    )
    if screening_context is None:
        plan_version = await session.scalar(
            select(PlanVersion)
            .where(PlanVersion.watch_id == watch_id)
            .order_by(PlanVersion.version.desc())
            .limit(1)
        )
        latest_run = await session.scalar(
            select(Run)
            .where(Run.watch_id == watch_id)
            .order_by(Run.created_at.desc())
            .limit(1)
        )
        if plan_version is None or latest_run is None:
            raise ReviewError(
                "SCREENING_CONTEXT_NOT_FOUND",
                "no run or plan is available for this paper",
            )
        run_id = latest_run.id
        plan_version_id = plan_version.id
    else:
        run_id = screening_context.run_id
        plan_version_id = screening_context.plan_version_id

    previous_status = watch_paper.inclusion_status
    watch_paper.inclusion_status = decision
    watch_paper.decision_source = DecisionSource.HUMAN.value

    human_note = note.strip() or (
        "人工审核：纳入" if decision == ScreeningStatus.INCLUDED.value else "人工审核：排除"
    )
    audit = ScreeningDecision(
        watch_paper_id=watch_paper.id,
        run_id=run_id,
        plan_version_id=plan_version_id,
        decision=(
            Decision.INCLUDE.value
            if decision == ScreeningStatus.INCLUDED.value
            else Decision.EXCLUDE.value
        ),
        decision_source=DecisionSource.HUMAN.value,
        criteria_hit=[],
        rationale=human_note,
        confidence_band=ConfidenceBand.HIGH.value,
        model_call_id=None,
    )
    session.add(audit)
    await session.commit()

    return HumanReviewResult(
        paper_id=paper_id,
        watch_paper_id=watch_paper.id,
        previous_status=previous_status,
        status=decision,
        decision_id=audit.id,
    )
