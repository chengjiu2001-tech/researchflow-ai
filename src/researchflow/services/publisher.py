import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.enums import (
    DatasetStatus,
    DecisionSource,
    RunMode,
    RunStatus,
    ScreeningStatus,
    StageStatus,
    WatchStatus,
)
from researchflow.models import (
    DatasetVersion,
    Paper,
    PaperIdentifier,
    Run,
    RunPaper,
    RunStage,
    Watch,
    WatchPaper,
    utcnow,
)
from researchflow.services.screening import append_warning
from researchflow.state import assert_run_transition

COUNT_KEYS = {
    ScreeningStatus.INCLUDED.value: "included",
    ScreeningStatus.EXCLUDED.value: "excluded",
    ScreeningStatus.BORDERLINE.value: "borderline",
    ScreeningStatus.FAILED.value: "failed",
    ScreeningStatus.PENDING.value: "pending",
}


class PublishError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def _get_stage(
    session: AsyncSession, run_id: uuid.UUID, name: str
) -> RunStage:
    stage = await session.scalar(
        select(RunStage).where(RunStage.run_id == run_id, RunStage.stage == name)
    )
    if stage is None:
        raise PublishError(f"RUN_STAGE_MISSING:{name}")
    return stage


async def _finish_stage(
    session: AsyncSession,
    run_id: uuid.UUID,
    name: str,
    status: StageStatus,
) -> None:
    stage = await _get_stage(session, run_id, name)
    stage.status = status.value
    stage.finished_at = utcnow()


def _effective_status(run_paper: RunPaper, watch_paper: WatchPaper) -> str:
    if watch_paper.decision_source == DecisionSource.HUMAN.value:
        return watch_paper.inclusion_status
    return run_paper.screening_status


async def _manifest_papers(
    session: AsyncSession, included: list[Paper]
) -> list[dict]:
    identifiers = (
        await session.scalars(
            select(PaperIdentifier)
            .where(PaperIdentifier.paper_id.in_([paper.id for paper in included]))
            .order_by(PaperIdentifier.is_primary.desc(), PaperIdentifier.id)
        )
    ).all()
    identifiers_by_paper: dict[uuid.UUID, dict[str, str]] = {}
    for identifier in identifiers:
        identifiers_by_paper.setdefault(identifier.paper_id, {}).setdefault(
            identifier.namespace, identifier.identifier
        )

    papers = []
    for paper in included:
        paper_identifiers = identifiers_by_paper.get(paper.id, {})
        papers.append(
            {
                "paper_id": str(paper.id),
                "title": paper.title,
                "publication_date": paper.publication_date.isoformat()
                if paper.publication_date
                else None,
                "venue": paper.venue,
                "authors": paper.authors,
                "doi": paper_identifiers.get("doi"),
                "arxiv_id": paper_identifiers.get("arxiv"),
                "url": paper.url,
                "source_scope": "ABSTRACT_ONLY",
            }
        )
    return papers


async def publish_candidate_run(session: AsyncSession, run_id: uuid.UUID) -> Run:
    run = await session.scalar(
        select(Run)
        .where(Run.id == run_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if run is None:
        await session.rollback()
        raise PublishError("RUN_NOT_FOUND")
    if run.status != RunStatus.SCREENING.value:
        await session.rollback()
        raise PublishError("RUN_NOT_SCREENED")

    try:
        assert_run_transition(run.status, RunStatus.PUBLISHING.value)
        run.status = RunStatus.PUBLISHING.value

        publishing_stage = await _get_stage(session, run.id, "PUBLISHING")
        publishing_stage.status = StageStatus.RUNNING.value
        publishing_stage.attempts += 1
        publishing_stage.started_at = utcnow()
        for skipped_name in ("EXTRACTING", "VERIFYING"):
            skipped = await session.scalar(
                select(RunStage).where(
                    RunStage.run_id == run.id, RunStage.stage == skipped_name
                )
            )
            if skipped is not None:
                skipped.status = StageStatus.SKIPPED.value
                skipped.finished_at = utcnow()
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    rows = (
        await session.execute(
            select(RunPaper, Paper, WatchPaper)
            .join(Paper, Paper.id == RunPaper.paper_id)
            .outerjoin(
                WatchPaper,
                (WatchPaper.watch_id == run.watch_id)
                & (WatchPaper.paper_id == RunPaper.paper_id),
            )
            .where(RunPaper.run_id == run.id)
        )
    ).all()
    if any(watch_paper is None for _, _, watch_paper in rows):
        await session.rollback()
        raise PublishError("WATCH_PAPER_MISSING")

    is_cumulative = run.mode != RunMode.BASELINE.value
    new_included = sum(
        1
        for run_paper, _, watch_paper in rows
        if _effective_status(run_paper, watch_paper)
        == ScreeningStatus.INCLUDED.value
    )
    if is_cumulative:
        live_rows = (
            await session.execute(
                select(Paper, WatchPaper)
                .join(WatchPaper, WatchPaper.paper_id == Paper.id)
                .where(WatchPaper.watch_id == run.watch_id)
            )
        ).all()
        statuses = [watch_paper.inclusion_status for _, watch_paper in live_rows]
        counts = {
            "candidates": len(live_rows),
            **{key: 0 for key in COUNT_KEYS.values()},
        }
        included = sorted(
            [
                paper
                for paper, watch_paper in live_rows
                if watch_paper.inclusion_status
                == ScreeningStatus.INCLUDED.value
            ],
            key=lambda paper: (paper.title, str(paper.id)),
        )
        should_publish = new_included > 0
    else:
        statuses = [
            _effective_status(run_paper, watch_paper)
            for run_paper, _, watch_paper in rows
        ]
        counts = {"candidates": len(rows), **{key: 0 for key in COUNT_KEYS.values()}}
        included = sorted(
            [
                paper
                for run_paper, paper, watch_paper in rows
                if _effective_status(run_paper, watch_paper)
                == ScreeningStatus.INCLUDED.value
            ],
            key=lambda paper: (paper.title, str(paper.id)),
        )
        should_publish = bool(included)

    for status in statuses:
        count_key = COUNT_KEYS.get(status)
        if count_key is None:
            await session.rollback()
            raise PublishError(f"INVALID_SCREENING_STATUS:{status}")
        counts[count_key] += 1

    manifest_papers = await _manifest_papers(session, included) if included else []

    try:
        watch = await session.scalar(
            select(Watch)
            .where(Watch.id == run.watch_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        if watch is None:
            raise PublishError("WATCH_NOT_FOUND")
        if watch.status == WatchStatus.ARCHIVED.value:
            raise PublishError("WATCH_ARCHIVED")

        if counts["borderline"]:
            append_warning(
                run,
                "BORDERLINE_DEFERRED",
                f"{counts['borderline']} borderline papers excluded from the "
                "candidate snapshot; Phase 2 review queue will resolve them",
            )

        if should_publish:
            version_number = (
                await session.scalar(
                    select(func.max(DatasetVersion.version_number)).where(
                        DatasetVersion.watch_id == watch.id
                    )
                )
                or 0
            ) + 1
            dataset = DatasetVersion(
                watch_id=watch.id,
                version_number=version_number,
                run_id=run.id,
                kind="CANDIDATE",
                status=DatasetStatus.REVIEWED.value,
                counts_json=counts,
                manifest_json={
                    "papers": manifest_papers,
                    "extraction_status": "DEFERRED",
                    "review_status": "NO_ITEMS",
                    "plan_version_id": str(run.plan_version_id),
                },
                reviewed_at=utcnow(),
            )
            session.add(dataset)
            await session.flush()

            if watch.current_dataset_version_id is not None:
                previous = await session.get(
                    DatasetVersion, watch.current_dataset_version_id
                )
                if previous is not None:
                    previous.status = DatasetStatus.SUPERSEDED.value
            watch.current_dataset_version_id = dataset.id
            watch.latest_reviewed_version_id = dataset.id
            run.dataset_version_id = dataset.id
            append_warning(
                run,
                "EXTRACTION_DEFERRED",
                "Phase 0-1 publishes a candidate snapshot; field extraction "
                "starts in Phase 2",
            )
        elif is_cumulative:
            append_warning(
                run,
                "NO_NEW_INCLUDED_PAPERS",
                "run added no included papers; current dataset kept",
            )
        else:
            append_warning(
                run,
                "NO_INCLUDED_PAPERS",
                "run completed without an included-paper dataset",
            )

        await _finish_stage(
            session, run.id, "PUBLISHING", StageStatus.SUCCEEDED
        )
        assert_run_transition(
            run.status, RunStatus.COMPLETED_WITH_WARNINGS.value
        )
        run.status = RunStatus.COMPLETED_WITH_WARNINGS.value
        run.finished_at = utcnow()
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    await session.refresh(run)
    return run
