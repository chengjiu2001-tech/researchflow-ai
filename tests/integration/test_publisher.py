import uuid
from datetime import date

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select

from researchflow.db import get_session
from researchflow.main import create_app
from researchflow.models import (
    DatasetVersion,
    Paper,
    PaperIdentifier,
    PlanVersion,
    Run,
    RunPaper,
    RunStage,
    Watch,
    WatchPaper,
)
from researchflow.services import publisher as publisher_module
from researchflow.services.publisher import PublishError, publish_candidate_run

STAGES = ("RETRIEVING", "NORMALIZING", "SCREENING", "EXTRACTING", "VERIFYING", "PUBLISHING")


class SessionOverride:
    def __init__(self, session):
        self.session = session

    async def __call__(self):
        yield self.session


async def make_watch_and_plan(session) -> tuple[Watch, PlanVersion]:
    watch = Watch(
        name="Agent memory",
        question="How do agents remember?",
        description="",
        sources=["openalex"],
        time_range={},
        schedule_json={},
        budget_json={},
        status="ACTIVE",
    )
    session.add(watch)
    await session.flush()
    plan = PlanVersion(
        watch_id=watch.id,
        version=1,
        status="ACTIVE",
        plan_json={},
        validation_json={"valid": True},
        pilot_json={"success": True},
    )
    session.add(plan)
    await session.flush()
    watch.active_plan_version_id = plan.id
    await session.commit()
    return watch, plan


async def make_run(session, watch: Watch, plan: PlanVersion) -> Run:
    run = Run(
        watch_id=watch.id,
        mode="BASELINE",
        status="SCREENING",
        plan_version_id=plan.id,
        budget_limit_usd=1,
        snapshot_json={},
    )
    session.add(run)
    await session.flush()
    for stage in STAGES:
        session.add(RunStage(run_id=run.id, stage=stage))
    await session.commit()
    return run


async def add_paper(
    session,
    watch: Watch,
    run: Run,
    title: str,
    status: str,
    *,
    doi: str | None = None,
    watch_status: str | None = None,
    decision_source: str = "AUTO",
) -> Paper:
    paper = Paper(
        title=title,
        abstract="Abstract",
        publication_date=date(2025, 1, 1),
        authors=["Ada"],
        url="https://example.org/paper",
    )
    session.add(paper)
    await session.flush()
    if doi:
        session.add(
            PaperIdentifier(
                paper_id=paper.id,
                namespace="doi",
                identifier=doi,
                is_primary=True,
            )
        )
    session.add(
        WatchPaper(
            watch_id=watch.id,
            paper_id=paper.id,
            inclusion_status=watch_status or status,
            decision_source=decision_source,
        )
    )
    session.add(RunPaper(run_id=run.id, paper_id=paper.id, screening_status=status))
    await session.commit()
    return paper


async def get_stages(session, run_id) -> dict[str, RunStage]:
    stages = (
        await session.scalars(select(RunStage).where(RunStage.run_id == run_id))
    ).all()
    return {stage.stage: stage for stage in stages}


def warning_codes(run: Run) -> set[str]:
    return {item["code"] for item in run.warnings_json}


def make_dataset_app(session):
    app = create_app()
    app.dependency_overrides[get_session] = SessionOverride(session)
    return app


async def publish_two_datasets(session) -> tuple[Watch, Run, Run]:
    watch, plan = await make_watch_and_plan(session)
    first_run = await make_run(session, watch, plan)
    await add_paper(session, watch, first_run, "First paper", "INCLUDED")
    await publish_candidate_run(session, first_run.id)

    second_run = await make_run(session, watch, plan)
    await add_paper(session, watch, second_run, "Second paper", "INCLUDED")
    await publish_candidate_run(session, second_run.id)
    return watch, first_run, second_run


@pytest.mark.asyncio
async def test_publish_creates_candidate_dataset_and_links_watch(db_session):
    watch, plan = await make_watch_and_plan(db_session)
    run = await make_run(db_session, watch, plan)
    included = await add_paper(
        db_session,
        watch,
        run,
        "Included paper",
        "INCLUDED",
        doi="10.1000/example",
    )
    await add_paper(db_session, watch, run, "Excluded paper", "EXCLUDED")

    finished = await publish_candidate_run(db_session, run.id)
    await db_session.refresh(finished)
    assert finished.status == "COMPLETED_WITH_WARNINGS"
    assert finished.dataset_version_id is not None
    assert finished.finished_at is not None
    assert "EXTRACTION_DEFERRED" in warning_codes(finished)

    dataset = await db_session.get(DatasetVersion, finished.dataset_version_id)
    assert dataset is not None
    assert dataset.kind == "CANDIDATE"
    assert dataset.status == "REVIEWED"
    assert dataset.reviewed_at is not None
    assert dataset.counts_json == {
        "candidates": 2,
        "included": 1,
        "excluded": 1,
        "borderline": 0,
        "failed": 0,
        "pending": 0,
    }
    assert dataset.manifest_json["papers"] == [
        {
            "paper_id": str(included.id),
            "title": "Included paper",
            "publication_date": "2025-01-01",
            "venue": None,
            "authors": ["Ada"],
            "doi": "10.1000/example",
            "arxiv_id": None,
            "url": "https://example.org/paper",
            "source_scope": "ABSTRACT_ONLY",
        }
    ]
    assert dataset.manifest_json["extraction_status"] == "DEFERRED"
    assert dataset.manifest_json["review_status"] == "NO_ITEMS"
    assert dataset.manifest_json["plan_version_id"] == str(plan.id)

    await db_session.refresh(watch)
    assert watch.current_dataset_version_id == dataset.id
    assert watch.latest_reviewed_version_id == dataset.id

    by_name = await get_stages(db_session, run.id)
    assert by_name["EXTRACTING"].status == "SKIPPED"
    assert by_name["VERIFYING"].status == "SKIPPED"
    assert by_name["PUBLISHING"].status == "SUCCEEDED"
    assert by_name["PUBLISHING"].attempts == 1
    assert by_name["PUBLISHING"].started_at is not None
    assert by_name["PUBLISHING"].finished_at is not None
    assert by_name["EXTRACTING"].finished_at is not None
    assert by_name["VERIFYING"].finished_at is not None


@pytest.mark.asyncio
async def test_publish_rejects_a_second_call_for_the_terminal_run(db_session):
    watch, plan = await make_watch_and_plan(db_session)
    run = await make_run(db_session, watch, plan)
    await add_paper(db_session, watch, run, "Included paper", "INCLUDED")
    await publish_candidate_run(db_session, run.id)

    with pytest.raises(PublishError) as exc:
        await publish_candidate_run(db_session, run.id)
    assert exc.value.code == "RUN_NOT_SCREENED"
    count = await db_session.scalar(select(func.count()).select_from(DatasetVersion))
    assert count == 1


@pytest.mark.asyncio
async def test_publish_rejects_a_run_paper_without_watch_paper(
    db_session, db_factory
):
    watch, plan = await make_watch_and_plan(db_session)
    watch_id = watch.id
    run = await make_run(db_session, watch, plan)
    paper = await add_paper(db_session, watch, run, "Orphaned paper", "INCLUDED")
    await db_session.execute(
        delete(WatchPaper).where(
            WatchPaper.watch_id == watch_id, WatchPaper.paper_id == paper.id
        )
    )
    await db_session.commit()

    with pytest.raises(PublishError) as exc:
        await publish_candidate_run(db_session, run.id)
    assert exc.value.code == "WATCH_PAPER_MISSING"

    async with db_factory() as session:
        stored_watch = await session.get(Watch, watch_id)
        assert stored_watch is not None
        assert stored_watch.current_dataset_version_id is None
        assert stored_watch.latest_reviewed_version_id is None
        assert await session.scalar(
            select(func.count()).select_from(DatasetVersion)
        ) == 0


@pytest.mark.asyncio
async def test_failed_final_commit_rolls_back_dataset_and_pointers(
    db_session, db_factory, monkeypatch
):
    watch, plan = await make_watch_and_plan(db_session)
    watch_id = watch.id
    first_run = await make_run(db_session, watch, plan)
    await add_paper(db_session, watch, first_run, "First paper", "INCLUDED")
    await publish_candidate_run(db_session, first_run.id)
    await db_session.refresh(watch)
    previous_dataset_id = watch.current_dataset_version_id
    assert previous_dataset_id is not None

    second_run = await make_run(db_session, watch, plan)
    second_run_id = second_run.id
    await add_paper(db_session, watch, second_run, "Second paper", "INCLUDED")

    async def explode(*args, **kwargs):
        raise RuntimeError("final publication transaction failed")

    monkeypatch.setattr(publisher_module, "_finish_stage", explode)
    with pytest.raises(RuntimeError, match="final publication transaction failed"):
        await publish_candidate_run(db_session, second_run_id)

    async with db_factory() as session:
        datasets = (
            await session.scalars(
                select(DatasetVersion).order_by(DatasetVersion.version_number)
            )
        ).all()
        assert len(datasets) == 1
        assert datasets[0].id == previous_dataset_id
        assert datasets[0].status == "REVIEWED"

        stored_watch = await session.get(Watch, watch_id)
        assert stored_watch is not None
        assert stored_watch.current_dataset_version_id == previous_dataset_id
        assert stored_watch.latest_reviewed_version_id == previous_dataset_id

        stored_run = await session.get(Run, second_run_id)
        assert stored_run is not None
        assert stored_run.status == "PUBLISHING"
        assert stored_run.dataset_version_id is None
        assert stored_run.finished_at is None

        publishing = await session.scalar(
            select(RunStage).where(
                RunStage.run_id == second_run_id, RunStage.stage == "PUBLISHING"
            )
        )
        assert publishing is not None
        assert publishing.status == "RUNNING"
        assert publishing.finished_at is None


@pytest.mark.asyncio
async def test_publish_allows_a_paused_watch(db_session):
    watch, plan = await make_watch_and_plan(db_session)
    run = await make_run(db_session, watch, plan)
    await add_paper(db_session, watch, run, "Included paper", "INCLUDED")
    watch.status = "PAUSED"
    await db_session.commit()

    finished = await publish_candidate_run(db_session, run.id)
    await db_session.refresh(watch)

    assert finished.status == "COMPLETED_WITH_WARNINGS"
    assert watch.status == "PAUSED"
    assert watch.current_dataset_version_id == finished.dataset_version_id
    assert watch.latest_reviewed_version_id == finished.dataset_version_id


@pytest.mark.asyncio
async def test_publish_uses_human_effective_membership(db_session):
    watch, plan = await make_watch_and_plan(db_session)
    run = await make_run(db_session, watch, plan)
    await add_paper(db_session, watch, run, "AUTO included", "INCLUDED")
    await add_paper(db_session, watch, run, "AUTO excluded", "EXCLUDED")
    await add_paper(
        db_session,
        watch,
        run,
        "HUMAN excluded despite AUTO include",
        "INCLUDED",
        watch_status="EXCLUDED",
        decision_source="HUMAN",
    )
    await add_paper(
        db_session,
        watch,
        run,
        "HUMAN included despite AUTO exclude",
        "EXCLUDED",
        watch_status="INCLUDED",
        decision_source="HUMAN",
    )

    finished = await publish_candidate_run(db_session, run.id)
    dataset = await db_session.get(DatasetVersion, finished.dataset_version_id)

    assert dataset is not None
    assert dataset.counts_json == {
        "candidates": 4,
        "included": 2,
        "excluded": 2,
        "borderline": 0,
        "failed": 0,
        "pending": 0,
    }
    assert [paper["title"] for paper in dataset.manifest_json["papers"]] == [
        "AUTO included",
        "HUMAN included despite AUTO exclude",
    ]

    audit = (
        await db_session.execute(
            select(Paper.title, RunPaper.screening_status)
            .join(Paper, Paper.id == RunPaper.paper_id)
            .where(RunPaper.run_id == run.id)
        )
    ).all()
    audit_by_title = dict(audit)
    assert audit_by_title["HUMAN excluded despite AUTO include"] == "INCLUDED"
    assert audit_by_title["HUMAN included despite AUTO exclude"] == "EXCLUDED"


@pytest.mark.asyncio
async def test_publish_defers_borderline_papers_with_warning(db_session):
    watch, plan = await make_watch_and_plan(db_session)
    run = await make_run(db_session, watch, plan)
    await add_paper(db_session, watch, run, "Included paper", "INCLUDED")
    await add_paper(db_session, watch, run, "Borderline paper", "BORDERLINE")

    finished = await publish_candidate_run(db_session, run.id)
    dataset = await db_session.get(DatasetVersion, finished.dataset_version_id)

    assert dataset is not None
    assert dataset.counts_json == {
        "candidates": 2,
        "included": 1,
        "excluded": 0,
        "borderline": 1,
        "failed": 0,
        "pending": 0,
    }
    assert [paper["title"] for paper in dataset.manifest_json["papers"]] == [
        "Included paper"
    ]
    assert "BORDERLINE_DEFERRED" in warning_codes(finished)

    borderline = await db_session.scalar(
        select(RunPaper)
        .join(Paper, Paper.id == RunPaper.paper_id)
        .where(RunPaper.run_id == run.id, Paper.title == "Borderline paper")
    )
    assert borderline is not None
    assert borderline.screening_status == "BORDERLINE"


@pytest.mark.asyncio
async def test_second_publish_supersedes_previous_dataset(db_session):
    watch, plan = await make_watch_and_plan(db_session)
    first_run = await make_run(db_session, watch, plan)
    await add_paper(db_session, watch, first_run, "First paper", "INCLUDED")
    first = await publish_candidate_run(db_session, first_run.id)
    first_dataset_id = first.dataset_version_id
    assert first_dataset_id is not None

    second_run = await make_run(db_session, watch, plan)
    await add_paper(db_session, watch, second_run, "Second paper", "INCLUDED")
    second = await publish_candidate_run(db_session, second_run.id)
    second_dataset_id = second.dataset_version_id
    assert second_dataset_id is not None

    await db_session.refresh(watch)
    datasets = (
        await db_session.scalars(
            select(DatasetVersion).order_by(DatasetVersion.version_number)
        )
    ).all()
    assert [dataset.version_number for dataset in datasets] == [1, 2]
    assert datasets[0].id == first_dataset_id
    assert datasets[0].status == "SUPERSEDED"
    assert datasets[1].id == second_dataset_id
    assert datasets[1].status == "REVIEWED"
    assert [paper["title"] for paper in datasets[1].manifest_json["papers"]] == [
        "Second paper"
    ]
    assert watch.current_dataset_version_id == second_dataset_id
    assert watch.latest_reviewed_version_id == second_dataset_id
    assert first_run.dataset_version_id == first_dataset_id
    assert second_run.dataset_version_id == second_dataset_id


@pytest.mark.asyncio
async def test_publish_with_zero_included_keeps_previous_dataset_and_pointers(
    db_session,
):
    watch, plan = await make_watch_and_plan(db_session)
    first_run = await make_run(db_session, watch, plan)
    await add_paper(db_session, watch, first_run, "Kept paper", "INCLUDED")
    await publish_candidate_run(db_session, first_run.id)
    await db_session.refresh(watch)
    previous_current = watch.current_dataset_version_id
    previous_reviewed = watch.latest_reviewed_version_id
    assert previous_current is not None
    assert previous_reviewed == previous_current

    second_run = await make_run(db_session, watch, plan)
    await add_paper(db_session, watch, second_run, "Rejected paper", "EXCLUDED")
    second = await publish_candidate_run(db_session, second_run.id)
    await db_session.refresh(second)
    await db_session.refresh(watch)
    previous_dataset = await db_session.get(DatasetVersion, previous_current)

    assert second.status == "COMPLETED_WITH_WARNINGS"
    assert second.dataset_version_id is None
    assert "NO_INCLUDED_PAPERS" in warning_codes(second)
    assert "EXTRACTION_DEFERRED" not in warning_codes(second)
    assert previous_dataset is not None
    assert previous_dataset.status == "REVIEWED"
    assert watch.current_dataset_version_id == previous_current
    assert watch.latest_reviewed_version_id == previous_reviewed
    assert (
        await db_session.scalar(select(func.count()).select_from(DatasetVersion)) == 1
    )

    by_name = await get_stages(db_session, second_run.id)
    assert by_name["EXTRACTING"].status == "SKIPPED"
    assert by_name["VERIFYING"].status == "SKIPPED"
    assert by_name["PUBLISHING"].status == "SUCCEEDED"


@pytest.mark.asyncio
async def test_list_datasets_orders_by_version_without_manifest(db_session):
    watch, _, _ = await publish_two_datasets(db_session)
    app = make_dataset_app(db_session)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(f"/api/v1/watches/{watch.id}/datasets")

    assert response.status_code == 200
    body = response.json()
    assert [item["version_number"] for item in body] == [2, 1]
    assert all("manifest" not in item for item in body)
    assert all(item["watch_id"] == str(watch.id) for item in body)
    assert body[0]["counts"]["included"] == 1


@pytest.mark.asyncio
async def test_dataset_detail_includes_manifest_and_counts(db_session):
    watch, plan = await make_watch_and_plan(db_session)
    run = await make_run(db_session, watch, plan)
    await add_paper(
        db_session,
        watch,
        run,
        "Included paper",
        "INCLUDED",
        doi="10.1000/detail",
    )
    finished = await publish_candidate_run(db_session, run.id)
    dataset = await db_session.get(DatasetVersion, finished.dataset_version_id)
    assert dataset is not None
    app = make_dataset_app(db_session)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(f"/api/v1/datasets/{dataset.id}")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == str(dataset.id)
    assert body["watch_id"] == str(watch.id)
    assert body["version_number"] == 1
    assert body["run_id"] == str(run.id)
    assert body["kind"] == "CANDIDATE"
    assert body["status"] == "REVIEWED"
    assert body["counts"] == dataset.counts_json
    assert isinstance(body["created_at"], str)
    assert isinstance(body["reviewed_at"], str)
    assert body["manifest"] == dataset.manifest_json
    assert body["manifest"]["papers"][0]["doi"] == "10.1000/detail"


@pytest.mark.asyncio
async def test_list_datasets_for_missing_watch_returns_404(db_session):
    app = make_dataset_app(db_session)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(f"/api/v1/watches/{uuid.uuid4()}/datasets")

    assert response.status_code == 404
    assert response.json() == {"code": "WATCH_NOT_FOUND"}


@pytest.mark.asyncio
async def test_get_missing_dataset_returns_404(db_session):
    app = make_dataset_app(db_session)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(f"/api/v1/datasets/{uuid.uuid4()}")

    assert response.status_code == 404
    assert response.json() == {"code": "DATASET_NOT_FOUND"}
