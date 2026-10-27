from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.config import Settings
from researchflow.enums import Decision, DecisionSource, ScreeningStatus
from researchflow.llm.gateway import JsonGateway, LLMError, LLMResult, record_model_call
from researchflow.llm.screen_agent import (
    ScreenAgent,
    ScreeningOutcome,
    ScreeningRecord,
    ScreeningValidationError,
)
from researchflow.models import (
    ModelCall,
    Paper,
    PlanVersion,
    Run,
    RunPaper,
    ScreeningDecision,
    WatchPaper,
)
from researchflow.services.compiler import PlanDraft


@dataclass
class ScreeningSummary:
    processed: int = 0
    failed: int = 0
    skipped: int = 0
    warnings: list[dict] = field(default_factory=list)


def append_warning(run: Run, code: str, message: str) -> None:
    run.warnings_json = [*run.warnings_json, {"code": code, "message": message}]


def _status_for(decision: str) -> str:
    if decision == Decision.INCLUDE.value:
        return ScreeningStatus.INCLUDED.value
    if decision == Decision.EXCLUDE.value:
        return ScreeningStatus.EXCLUDED.value
    return ScreeningStatus.BORDERLINE.value


async def _record_paid_call(
    session: AsyncSession,
    run: Run,
    llm_result: LLMResult,
    agent: ScreenAgent,
) -> ModelCall:
    """Persist a paid model call and its cost before any decision mapping."""
    model_call = await record_model_call(
        session,
        llm_result,
        watch_id=run.watch_id,
        run_id=run.id,
        stage="SCREENING",
        agent="screen",
        prompt_version=agent.prompt_version,
    )
    run.actual_cost_usd = Decimal(run.actual_cost_usd or 0) + llm_result.cost_usd
    await session.commit()
    return model_call


def _fail_batch(
    run: Run,
    batch: list[tuple[RunPaper, Paper]],
    exc: Exception,
    summary: ScreeningSummary,
) -> None:
    summary.failed += len(batch)
    append_warning(
        run, "SCREENING_BATCH_FAILED", f"{type(exc).__name__}: {exc}"[:500]
    )
    for run_paper, _ in batch:
        run_paper.screening_status = ScreeningStatus.FAILED.value
        run_paper.attempts += 1
        run_paper.error_class = type(exc).__name__
        run_paper.error_detail = str(exc)[:2000]


async def run_screening(
    session: AsyncSession,
    run: Run,
    gateway: JsonGateway,
    settings: Settings,
) -> ScreeningSummary:
    plan = PlanDraft.model_validate(run.snapshot_json["plan"])
    plan_row = await session.get(PlanVersion, run.plan_version_id)
    if plan_row is None:
        raise RuntimeError("run plan version is missing")

    rows = (
        await session.execute(
            select(RunPaper, Paper)
            .join(Paper, Paper.id == RunPaper.paper_id)
            .where(
                RunPaper.run_id == run.id,
                RunPaper.screening_status == ScreeningStatus.PENDING.value,
            )
            .order_by(RunPaper.created_at)
        )
    ).all()
    summary = ScreeningSummary()
    agent = ScreenAgent(gateway, model=settings.deepseek_flash_model)
    batch_size = max(1, settings.screening_batch_size)

    for offset in range(0, len(rows), batch_size):
        batch = rows[offset : offset + batch_size]
        budget_limit = Decimal(run.budget_limit_usd or 0)
        if Decimal(run.actual_cost_usd or 0) >= budget_limit:
            summary.skipped = len(rows) - offset
            append_warning(run, "BUDGET_LIMITED", "screening stopped before a batch")
            summary.warnings.append(
                {"code": "BUDGET_LIMITED", "message": f"skipped={summary.skipped}"}
            )
            await session.commit()
            break

        records = [
            ScreeningRecord(
                record_id=str(paper.id),
                title=paper.title,
                abstract=paper.abstract or "",
            )
            for _, paper in batch
        ]
        try:
            outcome: ScreeningOutcome = await agent.screen_batch(plan, records)
        except ScreeningValidationError as exc:
            # The gateway was paid even though the batch was invalid. Account
            # for it before marking the batch failed.
            await _record_paid_call(session, run, exc.result, agent)
            _fail_batch(run, batch, exc, summary)
            await session.commit()
            continue
        except (LLMError, TypeError, ValueError) as exc:
            _fail_batch(run, batch, exc, summary)
            await session.commit()
            continue

        model_call = await _record_paid_call(session, run, outcome.llm_result, agent)

        # Preflight every WatchPaper before mutating any run paper. A missing
        # row must fail the run while leaving the paid cost committed and the
        # batch untouched.
        paper_ids = [paper.id for _, paper in batch]
        watch_papers = (
            await session.scalars(
                select(WatchPaper).where(
                    WatchPaper.watch_id == run.watch_id,
                    WatchPaper.paper_id.in_(paper_ids),
                )
            )
        ).all()
        watch_paper_by_paper = {
            watch_paper.paper_id: watch_paper for watch_paper in watch_papers
        }
        missing = [
            str(paper_id)
            for paper_id in paper_ids
            if paper_id not in watch_paper_by_paper
        ]
        if missing:
            await session.rollback()
            raise RuntimeError(f"watch_paper missing for paper(s): {', '.join(missing)}")

        try:
            by_id = {item.record_id: item for item in outcome.result.decisions}
            for run_paper, paper in batch:
                item = by_id[str(paper.id)]
                watch_paper = watch_paper_by_paper[paper.id]
                screening_status = _status_for(item.decision)
                run_paper.screening_status = screening_status
                run_paper.error_class = None
                run_paper.error_detail = None
                if watch_paper.decision_source != DecisionSource.HUMAN.value:
                    watch_paper.inclusion_status = screening_status
                    watch_paper.decision_source = DecisionSource.AUTO.value
                    watch_paper.last_evaluated_plan_version_id = plan_row.id
                session.add(
                    ScreeningDecision(
                        watch_paper_id=watch_paper.id,
                        run_id=run.id,
                        plan_version_id=plan_row.id,
                        decision=item.decision,
                        decision_source=DecisionSource.AUTO.value,
                        criteria_hit=item.criteria_hit,
                        rationale=item.rationale,
                        confidence_band=item.confidence_band,
                        model_call_id=model_call.id,
                    )
                )
                summary.processed += 1
            await session.commit()
        except Exception:
            # Never let the failure handler commit a partially mapped batch.
            await session.rollback()
            raise

    append_warning(
        run,
        "SCREENING_COMPLETE",
        f"processed={summary.processed}, failed={summary.failed}",
    )
    summary.warnings.append(
        {"code": "SCREENING_COMPLETE", "message": f"processed={summary.processed}"}
    )
    await session.commit()
    return summary
