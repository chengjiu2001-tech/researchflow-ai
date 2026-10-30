import csv
import io
import uuid
from datetime import UTC, date, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from researchflow.db import get_session
from researchflow.main import create_app
from researchflow.models import (
    Paper,
    PaperIdentifier,
    PaperSource,
    PlanVersion,
    Run,
    RunPaper,
    ScreeningDecision,
    Watch,
    WatchPaper,
)


class SessionOverride:
    def __init__(self, session):
        self.session = session

    async def __call__(self):
        yield self.session


async def seed_review_library(session) -> tuple[Watch, dict[str, Paper]]:
    watch = Watch(
        name="Review topic",
        question="Which papers matter?",
        description="",
        sources=["openalex", "arxiv"],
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
    run = Run(
        watch_id=watch.id,
        mode="BASELINE",
        status="COMPLETED_WITH_WARNINGS",
        plan_version_id=plan.id,
        budget_limit_usd=1,
        actual_cost_usd=0,
        snapshot_json={},
        started_at=datetime(2025, 1, 1, tzinfo=UTC),
        finished_at=datetime(2025, 1, 1, tzinfo=UTC),
    )
    session.add(run)
    await session.flush()

    specs = [
        {
            "title": "Included memory paper",
            "status": "INCLUDED",
            "decision": "INCLUDE",
            "rationale": "clearly relevant",
            "venue": "Journal of Memory",
            "doi": "10.1000/included",
            "arxiv_id": None,
            "authors": ["Ada Lovelace"],
        },
        {
            "title": "Borderline memory paper",
            "status": "BORDERLINE",
            "decision": "BORDERLINE",
            "rationale": "needs a human judgment call",
            "venue": "arXiv",
            "doi": "10.1000/borderline",
            "arxiv_id": "2501.00001",
            "authors": ["Grace Hopper"],
        },
        {
            "title": "Excluded memory paper",
            "status": "EXCLUDED",
            "decision": "EXCLUDE",
            "rationale": "off topic",
            "venue": None,
            "doi": None,
            "arxiv_id": "2501.00002",
            "authors": ["Alan Turing"],
        },
    ]
    papers: dict[str, Paper] = {}
    for spec in specs:
        paper = Paper(
            title=spec["title"],
            abstract=f"Abstract for {spec['title']}",
            publication_date=date(2025, 1, 1),
            authors=spec["authors"],
            venue=spec["venue"],
            url=f"https://example.org/{uuid.uuid4().hex}",
        )
        session.add(paper)
        await session.flush()
        if spec["doi"]:
            session.add(
                PaperIdentifier(
                    paper_id=paper.id,
                    namespace="doi",
                    identifier=spec["doi"],
                    is_primary=True,
                )
            )
        if spec["arxiv_id"]:
            session.add(
                PaperIdentifier(
                    paper_id=paper.id,
                    namespace="arxiv",
                    identifier=spec["arxiv_id"],
                    is_primary=not bool(spec["doi"]),
                )
            )
        for source in ("openalex", "arxiv"):
            session.add(
                PaperSource(
                    paper_id=paper.id,
                    source=source,
                    source_record_id=f"{source}-{paper.id.hex}",
                )
            )
        watch_paper = WatchPaper(
            watch_id=watch.id,
            paper_id=paper.id,
            inclusion_status=spec["status"],
            decision_source="AUTO",
        )
        session.add(watch_paper)
        session.add(
            RunPaper(
                run_id=run.id,
                paper_id=paper.id,
                screening_status=spec["status"],
            )
        )
        await session.flush()
        session.add(
            ScreeningDecision(
                watch_paper_id=watch_paper.id,
                run_id=run.id,
                plan_version_id=plan.id,
                decision=spec["decision"],
                decision_source="AUTO",
                criteria_hit=["memory"] if spec["decision"] != "EXCLUDE" else [],
                rationale=spec["rationale"],
                confidence_band="MEDIUM",
            )
        )
        papers[spec["status"]] = paper
    await session.commit()
    return watch, papers


def make_client(session) -> AsyncClient:
    app = create_app()
    app.dependency_overrides[get_session] = SessionOverride(session)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_export_endpoint_supports_all_formats_statuses_and_title_filter(db_session):
    watch, papers = await seed_review_library(db_session)

    async with make_client(db_session) as client:
        csv_response = await client.get(
            f"/api/v1/watches/{watch.id}/papers/export",
            params={"status": "BORDERLINE", "format": "csv"},
        )
        assert csv_response.status_code == 200
        assert csv_response.headers["x-researchflow-record-count"] == "1"
        assert 'filename="researchflow-borderline-' in csv_response.headers[
            "content-disposition"
        ]
        assert csv_response.content.startswith(b"\xef\xbb\xbf")
        rows = list(
            csv.DictReader(io.StringIO(csv_response.content.decode("utf-8-sig")))
        )
        assert len(rows) == 1
        assert rows[0]["Title"] == papers["BORDERLINE"].title
        assert rows[0]["Inclusion Status"] == "BORDERLINE"
        assert rows[0]["DOI"] == "10.1000/borderline"
        assert rows[0]["arXiv ID"] == "2501.00001"
        assert rows[0]["Auto Rationale"] == "needs a human judgment call"
        assert rows[0]["Sources"] == "arxiv; openalex"

        ris_response = await client.get(
            f"/api/v1/watches/{watch.id}/papers/export",
            params={"status": "INCLUDED", "format": "ris"},
        )
        assert ris_response.status_code == 200
        assert ris_response.headers["content-type"].startswith(
            "application/x-research-info-systems"
        )
        ris = ris_response.content.decode("utf-8")
        assert "TY  - JOUR\n" in ris
        assert "TI  - Included memory paper\n" in ris
        assert "AU  - Ada Lovelace\n" in ris
        assert "DO  - 10.1000/included\n" in ris
        assert ris.count("ER  - ") == 1
        assert not ris_response.content.startswith(b"\xef\xbb\xbf")

        bib_response = await client.get(
            f"/api/v1/watches/{watch.id}/papers/export",
            params={"status": "EXCLUDED", "format": "bibtex"},
        )
        assert bib_response.status_code == 200
        assert bib_response.headers["content-type"].startswith("application/x-bibtex")
        bib = bib_response.content.decode("utf-8")
        assert bib.startswith("@misc{")
        assert "title = {Excluded memory paper}" in bib
        assert "eprint = {2501.00002}" in bib
        assert "archivePrefix = {arXiv}" in bib

        filtered = await client.get(
            f"/api/v1/watches/{watch.id}/papers/export",
            params={"status": "ALL", "format": "csv", "q": "Borderline"},
        )
        assert filtered.status_code == 200
        assert filtered.headers["x-researchflow-record-count"] == "1"

        all_papers = await client.get(
            f"/api/v1/watches/{watch.id}/papers/export",
            params={"format": "csv"},
        )
        assert all_papers.headers["x-researchflow-record-count"] == "3"

        invalid_format = await client.get(
            f"/api/v1/watches/{watch.id}/papers/export",
            params={"format": "docx"},
        )
        assert invalid_format.status_code == 422

        missing = await client.get(
            f"/api/v1/watches/{uuid.uuid4()}/papers/export",
            params={"format": "csv"},
        )
        assert missing.status_code == 404
        assert missing.json() == {"code": "WATCH_NOT_FOUND"}


@pytest.mark.asyncio
async def test_human_review_updates_live_exports_and_writes_audit(db_session):
    watch, papers = await seed_review_library(db_session)
    borderline = papers["BORDERLINE"]

    async with make_client(db_session) as client:
        response = await client.post(
            f"/api/v1/watches/{watch.id}/papers/{borderline.id}/review",
            json={"decision": "INCLUDED", "note": "团队讨论后纳入"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "INCLUDED"
        assert body["previous_status"] == "BORDERLINE"

        watch_paper = await db_session.scalar(
            select(WatchPaper).where(
                WatchPaper.watch_id == watch.id,
                WatchPaper.paper_id == borderline.id,
            )
        )
        assert watch_paper.inclusion_status == "INCLUDED"
        assert watch_paper.decision_source == "HUMAN"

        humans = (
            await db_session.scalars(
                select(ScreeningDecision).where(
                    ScreeningDecision.watch_paper_id == watch_paper.id,
                    ScreeningDecision.decision_source == "HUMAN",
                )
            )
        ).all()
        assert len(humans) == 1
        assert humans[0].decision == "INCLUDE"
        assert humans[0].rationale == "团队讨论后纳入"
        assert humans[0].confidence_band == "HIGH"

        included_export = await client.get(
            f"/api/v1/watches/{watch.id}/papers/export",
            params={"status": "INCLUDED", "format": "csv"},
        )
        assert included_export.headers["x-researchflow-record-count"] == "2"
        assert borderline.title in included_export.content.decode("utf-8-sig")

        borderline_export = await client.get(
            f"/api/v1/watches/{watch.id}/papers/export",
            params={"status": "BORDERLINE", "format": "csv"},
        )
        assert borderline_export.headers["x-researchflow-record-count"] == "0"

        reviewed_again = await client.post(
            f"/api/v1/watches/{watch.id}/papers/{borderline.id}/review",
            json={"decision": "EXCLUDED", "note": ""},
        )
        assert reviewed_again.status_code == 409
        assert reviewed_again.json()["code"] == "PAPER_NOT_BORDERLINE"

        not_borderline = await client.post(
            f"/api/v1/watches/{watch.id}/papers/{papers['INCLUDED'].id}/review",
            json={"decision": "EXCLUDED", "note": ""},
        )
        assert not_borderline.status_code == 409
        assert not_borderline.json()["code"] == "PAPER_NOT_BORDERLINE"

        missing = await client.post(
            f"/api/v1/watches/{watch.id}/papers/{uuid.uuid4()}/review",
            json={"decision": "INCLUDED", "note": ""},
        )
        assert missing.status_code == 404
        assert missing.json()["code"] == "PAPER_NOT_IN_WATCH"


@pytest.mark.asyncio
async def test_review_page_and_form_post_apply_decision(db_session):
    watch, papers = await seed_review_library(db_session)
    borderline = papers["BORDERLINE"]

    async with make_client(db_session) as client:
        watch_page = await client.get(f"/watches/{watch.id}")
        assert watch_page.status_code == 200
        assert "Borderline 人工审核（1）" in watch_page.text
        assert "导出实时文献集合" in watch_page.text
        assert (
            f"/api/v1/watches/{watch.id}/papers/export?status=BORDERLINE&amp;format=ris"
            in watch_page.text
        )

        review_page = await client.get(f"/watches/{watch.id}/review")
        assert review_page.status_code == 200
        assert borderline.title in review_page.text
        assert "needs a human judgment call" in review_page.text
        assert (
            f'action="/watches/{watch.id}/papers/{borderline.id}/review"'
            in review_page.text
        )
        assert "RIS（EndNote）" in review_page.text

        invalid = await client.post(
            f"/watches/{watch.id}/papers/{borderline.id}/review",
            data={"decision": "MAYBE", "note": ""},
        )
        assert invalid.status_code == 303
        assert invalid.headers["location"].endswith("error=INVALID_REVIEW_DECISION")

        too_long = await client.post(
            f"/watches/{watch.id}/papers/{borderline.id}/review",
            data={"decision": "INCLUDED", "note": "x" * 2001},
        )
        assert too_long.status_code == 303
        assert too_long.headers["location"].endswith("error=NOTE_TOO_LONG")

        posted = await client.post(
            f"/watches/{watch.id}/papers/{borderline.id}/review",
            data={"decision": "EXCLUDED", "note": "不纳入当前综述"},
        )
        assert posted.status_code == 303
        assert posted.headers["location"].endswith("reviewed=EXCLUDED")

        after = await client.get(posted.headers["location"])
        assert after.status_code == 200
        assert "审核已保存：已排除" in after.text
        assert borderline.title not in after.text

        excluded_export = await client.get(
            f"/api/v1/watches/{watch.id}/papers/export",
            params={"status": "EXCLUDED", "format": "ris"},
        )
        assert excluded_export.headers["x-researchflow-record-count"] == "2"
        assert "不纳入当前综述" in excluded_export.content.decode("utf-8")
