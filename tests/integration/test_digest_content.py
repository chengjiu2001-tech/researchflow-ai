import uuid
from datetime import date, datetime
from decimal import Decimal

from researchflow.config import Settings
from researchflow.enums import (
    DecisionSource,
    RunStatus,
    ScreeningStatus,
)
from researchflow.models import (
    Paper,
    PaperIdentifier,
    PlanVersion,
    Run,
    RunPaper,
    RunSource,
    ScreeningDecision,
    Watch,
    WatchPaper,
    utcnow,
)
from researchflow.services.app_settings import get_or_create_app_settings
from researchflow.services.digests import build_digest_content


async def test_build_digest_content_uses_effective_status_and_full_snapshot(
    db_session,
):
    now = utcnow()
    watch = Watch(
        name="Agent memory",
        question="How do agents remember?",
        sources=["openalex"],
    )
    db_session.add(watch)
    await db_session.flush()
    plan = PlanVersion(
        watch_id=watch.id,
        version=1,
        status="ACTIVE",
        plan_json={},
    )
    db_session.add(plan)
    await db_session.flush()
    run = Run(
        watch_id=watch.id,
        mode="DELTA",
        trigger_type="SCHEDULE",
        status=RunStatus.COMPLETED_WITH_WARNINGS.value,
        plan_version_id=plan.id,
        budget_limit_usd=Decimal("3.0000"),
        actual_cost_usd=Decimal("0.012300"),
        warnings_json=[
            {"code": "SOURCE_SEARCH_FAILED", "message": "raw secret error"},
            {"code": "BACKFILL_SCREENING", "message": "raw backfill"},
        ],
        started_at=datetime(2026, 10, 28, 10, 0, tzinfo=now.tzinfo),
        finished_at=now,
    )
    db_session.add(run)
    await db_session.flush()

    specs = [
        ("Alpha", ScreeningStatus.EXCLUDED, "HUMAN", "INCLUDED"),
        ("Beta", ScreeningStatus.BORDERLINE, "AUTO", None),
        ("Gamma", ScreeningStatus.INCLUDED, "AUTO", None),
        ("Delta", ScreeningStatus.EXCLUDED, "HUMAN", "INCLUDED"),
        ("Epsilon", ScreeningStatus.PENDING, "AUTO", None),
        ("Zeta", ScreeningStatus.FAILED, "AUTO", None),
    ]
    created: dict[str, tuple[Paper, WatchPaper | None]] = {}
    for title, run_status, source, human_status in specs:
        paper = Paper(
            title=f"{title} memory",
            abstract="abstract",
            publication_date=date(2026, 10, 1),
            venue="Venue",
            authors=["Ada", "Bob"],
            url=f"https://example.org/{title.lower()}",
        )
        db_session.add(paper)
        await db_session.flush()
        db_session.add(
            RunPaper(
                run_id=run.id,
                paper_id=paper.id,
                screening_status=run_status.value,
            )
        )
        wp = None
        if source == "HUMAN":
            wp = WatchPaper(
                watch_id=watch.id,
                paper_id=paper.id,
                inclusion_status=human_status,
                decision_source=DecisionSource.HUMAN.value,
            )
            db_session.add(wp)
            await db_session.flush()
            db_session.add(
                ScreeningDecision(
                    watch_paper_id=wp.id,
                    run_id=run.id,
                    plan_version_id=plan.id,
                    decision="INCLUDE",
                    decision_source=DecisionSource.HUMAN.value,
                    criteria_hit=[],
                    rationale=f"{title} human rationale",
                    confidence_band="HIGH",
                )
            )
        elif human_status is None and title == "Beta":
            wp = WatchPaper(
                watch_id=watch.id,
                paper_id=paper.id,
                inclusion_status=ScreeningStatus.PENDING.value,
                decision_source=DecisionSource.AUTO.value,
            )
            db_session.add(wp)
            await db_session.flush()
            db_session.add(
                ScreeningDecision(
                    watch_paper_id=wp.id,
                    run_id=run.id,
                    plan_version_id=plan.id,
                    decision="BORDERLINE",
                    criteria_hit=["memory"],
                    rationale="needs a human look",
                    confidence_band="MEDIUM",
                )
            )
        created[title] = (paper, wp)

    db_session.add(
        PaperIdentifier(
            paper_id=created["Beta"][0].id,
            namespace="arxiv",
            identifier="2501.00001",
            is_primary=True,
        )
    )
    db_session.add(
        PaperIdentifier(
            paper_id=created["Gamma"][0].id,
            namespace="doi",
            identifier="10.1000/gamma",
            is_primary=True,
        )
    )
    db_session.add_all(
        [
            RunSource(
                run_id=run.id,
                source="openalex",
                query_hash="q1",
                status="PARTIAL",
                records_seen=50,
                records_new=6,
                records_known=20,
                coverage_gap_json={"reason": "PAGINATION_LIMIT_REACHED"},
            ),
            RunSource(
                run_id=run.id,
                source="arxiv",
                query_hash="q2",
                status="SUCCEEDED",
                records_seen=10,
                records_new=0,
                records_known=30,
                coverage_gap_json={},
            ),
        ]
    )
    await get_or_create_app_settings(db_session)
    await db_session.commit()

    digest_id = uuid.uuid4()
    content = await build_digest_content(
        db_session,
        run,
        Settings(_env_file=None),
        digest_id=digest_id,
        now=now,
    )

    assert content["version"] == 1
    assert content["watch"]["name"] == "Agent memory"
    assert content["run"]["actual_cost_usd"] == "0.012300"
    assert content["run"]["budget_limit_usd"] == "3.0000"
    assert content["counts"] == {
        "candidates": 6,
        "included": 3,
        "borderline": 1,
        "excluded": 0,
        "failed": 1,
        "pending": 1,
        "known_skipped": 50,
    }
    assert [paper["title"] for paper in content["actionable_papers"]] == [
        "Alpha memory",
        "Delta memory",
        "Gamma memory",
        "Beta memory",
    ]
    alpha, delta, gamma_result, beta = content["actionable_papers"]
    assert alpha["effective_status"] == "INCLUDED"
    assert alpha["rationale"] == "Alpha human rationale"
    assert delta["watch_paper_id"] is not None
    assert gamma_result["watch_paper_id"] is None
    assert gamma_result["effective_status"] == "INCLUDED"
    assert beta["effective_status"] == "BORDERLINE"
    assert beta["arxiv_id"] == "2501.00001"
    assert alpha["doi"] is None
    assert content["sources"] == [
        {
            "source": "arxiv",
            "status": "SUCCEEDED",
            "records_seen": 10,
            "records_new": 0,
            "records_known": 30,
            "coverage_gap": {},
        },
        {
            "source": "openalex",
            "status": "PARTIAL",
            "records_seen": 50,
            "records_new": 6,
            "records_known": 20,
            "coverage_gap": {"reason": "PAGINATION_LIMIT_REACHED"},
        },
    ]
    assert content["run"]["warnings"][0]["message"] == "raw secret error"
    assert content["budget"]["enabled"] is True
    assert content["budget"]["limit_usd"] == "30.00"
    assert content["links"]["digest"] == f"/digests/{digest_id}"
    assert content["links"]["dataset"] is None
