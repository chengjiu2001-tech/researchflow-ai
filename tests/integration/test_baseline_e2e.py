import re
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient

from researchflow.config import Settings
from researchflow.connectors.base import ConnectorCapabilities, SearchPage, SourcePaper
from researchflow.db import get_session
from researchflow.jobs import run_available_once
from researchflow.llm.gateway import LLMResult, LLMUsage
from researchflow.llm.screen_agent import ScreeningBatchResult, ScreeningDecisionItem
from researchflow.main import create_app
from researchflow.models import Paper, PaperIdentifier, PlanVersion, Watch, WatchPaper
from researchflow.runtime import Services
from researchflow.services.compiler import FieldSpec, PlanDraft, PlanTimeRange, SourceQuery
from researchflow.services.runs import RUN_STAGE_NAMES
from researchflow.services.worker_handlers import build_handlers

SCRIPT_TITLE = "Memory for agents <script>alert(1)</script>"


class SessionOverride:
    def __init__(self, session):
        self.session = session

    async def __call__(self):
        yield self.session


class FakeConnector:
    name = "openalex"
    capabilities = ConnectorCapabilities(True, True, 25)

    async def search(self, spec):
        return SearchPage(
            papers=[
                SourcePaper(
                    source="openalex",
                    source_record_id="W1",
                    title=SCRIPT_TITLE,
                    abstract="We test a memory module.",
                    publication_date=date(2025, 1, 1),
                    authors=["Ada"],
                    doi="10.1000/e2e",
                    arxiv_id=None,
                    url="https://example.org/e2e",
                    license="cc-by",
                    oa_status="gold",
                    venue="Example",
                    source_updated_at=datetime(2025, 1, 1, tzinfo=UTC),
                    raw={"id": "W1"},
                )
            ],
            next_cursor=None,
        )


class E2EGateway:
    async def complete_json(self, **kwargs):
        response_model = kwargs["response_model"]
        if response_model is PlanDraft:
            content = PlanDraft(
                topic="Agent memory",
                summary="memory",
                concepts=["agent memory"],
                sources=["openalex"],
                time_range=PlanTimeRange(from_=date(2024, 1, 1), to=None),
                source_queries=[SourceQuery(source="openalex", query="agent memory")],
                inclusion_rules=["must study memory"],
                exclusion_rules=["not a research paper"],
                field_schema=[FieldSpec(key="memory_type", label="Memory type", type="string")],
                estimated_yield={"candidates_per_month": 1},
            )
        elif response_model is ScreeningBatchResult:
            ids = re.findall(r'"record_id"\s*:\s*"([0-9a-f-]{36})"', kwargs["user"])
            content = ScreeningBatchResult(
                decisions=[
                    ScreeningDecisionItem(
                        record_id=record_id,
                        decision="INCLUDE",
                        criteria_hit=["must study memory"],
                        rationale="memory module",
                        confidence_band="HIGH",
                    )
                    for record_id in ids
                ]
            )
        else:
            raise AssertionError(f"unexpected response model: {response_model}")
        return LLMResult(
            content=content,
            model=kwargs["model"],
            provider_model="fake",
            usage=LLMUsage(10, 0, 5),
            cost_usd=Decimal("0.000100"),
            request_id="e2e-request",
            input_hash="h" * 64,
        )


@pytest.mark.asyncio
async def test_full_candidate_flow_from_http_to_ui(db_session, db_factory):
    settings = Settings(_env_file=None, deepseek_api_key="test", screening_batch_size=10)
    services = Services(
        settings=settings,
        gateway=E2EGateway(),
        connectors={"openalex": FakeConnector()},
    )
    app = create_app(services=services)
    app.dependency_overrides[get_session] = SessionOverride(db_session)
    handlers = build_handlers(services)
    transport = ASGITransport(app=app)

    async def run_job_once():
        assert await run_available_once(db_factory, handlers, worker_id="e2e")
        db_session.expire_all()

    missing_id = uuid.uuid4()

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        watched = await client.post(
            "/api/v1/watches",
            json={
                "name": "Agent memory",
                "question": "How do agents remember?",
                "description": "",
                "sources": ["openalex"],
                "time_range": {"from": "2024-01-01", "to": None},
            },
        )
        assert watched.status_code == 201
        watch_id = watched.json()["id"]

        plan_request = await client.post(f"/api/v1/watches/{watch_id}/plans")
        assert plan_request.status_code == 202
        await run_job_once()

        plan = await client.get(f"/api/v1/watches/{watch_id}/plans/1")
        assert plan.status_code == 200
        assert plan.json()["status"] == "VALIDATED"

        validated_page = await client.get(f"/watches/{watch_id}")
        assert validated_page.status_code == 200
        assert "预计筛选" not in validated_page.text

        pilot = await client.post(f"/api/v1/watches/{watch_id}/plans/1/pilot")
        assert pilot.status_code == 202
        await run_job_once()
        plan = await client.get(f"/api/v1/watches/{watch_id}/plans/1")
        assert plan.json()["pilot"]["success"] is True

        approved = await client.post(
            f"/api/v1/watches/{watch_id}/plans/1/approve", json={}
        )
        assert approved.status_code == 200

        created_run = await client.post(
            f"/api/v1/watches/{watch_id}/runs", json={"budget_limit_usd": 1}
        )
        assert created_run.status_code == 202
        run_id = created_run.json()["id"]
        await run_job_once()

        run = await client.get(f"/api/v1/runs/{run_id}")
        assert run.status_code == 200
        run_body = run.json()
        assert run_body["status"] == "COMPLETED_WITH_WARNINGS"
        assert run_body["dataset_version_id"] is not None
        dataset_id = run_body["dataset_version_id"]

        dataset = await client.get(f"/api/v1/datasets/{dataset_id}")
        assert dataset.status_code == 200
        dataset_body = dataset.json()
        assert dataset_body["version_number"] == 1
        assert dataset_body["kind"] == "CANDIDATE"
        assert dataset_body["status"] == "REVIEWED"
        assert dataset_body["counts"]["included"] == 1
        assert dataset_body["manifest"]["extraction_status"] == "DEFERRED"

        home_page = await client.get("/")
        assert home_page.status_code == 200
        assert "Agent memory" in home_page.text
        assert "已发布" in home_page.text

        watch_page = await client.get(f"/watches/{watch_id}")
        assert watch_page.status_code == 200
        assert "Agent memory" in watch_page.text
        assert "预计筛选" in watch_page.text

        papers_api = await client.get(
            f"/api/v1/watches/{watch_id}/papers", params={"status": "INCLUDED"}
        )
        assert papers_api.status_code == 200
        papers_body = papers_api.json()
        assert papers_body["total"] == 1
        assert len(papers_body["items"]) == 1
        assert papers_body["items"][0]["title"] == SCRIPT_TITLE
        assert papers_body["items"][0]["identifiers"]["doi"] == "10.1000/e2e"

        papers_page = await client.get(f"/watches/{watch_id}/papers?status=INCLUDED")
        assert papers_page.status_code == 200
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in papers_page.text
        assert "<script>alert(1)</script>" not in papers_page.text

        fallback_page = await client.get(f"/watches/{watch_id}/papers?status=BOGUS")
        assert fallback_page.status_code == 200
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in fallback_page.text

        run_page = await client.get(f"/runs/{run_id}")
        assert run_page.status_code == 200
        assert "COMPLETED_WITH_WARNINGS" in run_page.text
        assert "逐源状态" in run_page.text
        assert "openalex" in run_page.text
        assert "SUCCEEDED" in run_page.text
        rendered_stages = re.findall(
            r"<td>\s*(RETRIEVING|NORMALIZING|SCREENING|EXTRACTING|VERIFYING|PUBLISHING)\s*</td>",
            run_page.text,
        )
        assert rendered_stages == list(RUN_STAGE_NAMES)

        dataset_page = await client.get(f"/datasets/{dataset_id}")
        assert dataset_page.status_code == 200
        assert "DEFERRED" in dataset_page.text
        assert "PDF" not in dataset_page.text

        first_page = await client.get(
            f"/api/v1/watches/{watch_id}/papers",
            params={"limit": 1, "offset": 0},
        )
        assert first_page.status_code == 200
        assert len(first_page.json()["items"]) == 1
        assert first_page.json()["total"] == 1

        second_page = await client.get(
            f"/api/v1/watches/{watch_id}/papers",
            params={"limit": 1, "offset": 1},
        )
        assert second_page.status_code == 200
        assert second_page.json()["items"] == []
        assert second_page.json()["total"] == 1

        title_match = await client.get(
            f"/api/v1/watches/{watch_id}/papers", params={"q": "mEMORY"}
        )
        assert title_match.status_code == 200
        assert title_match.json()["total"] == 1

        title_miss = await client.get(
            f"/api/v1/watches/{watch_id}/papers", params={"q": "no-such-title"}
        )
        assert title_miss.status_code == 200
        assert title_miss.json()["total"] == 0

        excluded = await client.get(
            f"/api/v1/watches/{watch_id}/papers", params={"status": "EXCLUDED"}
        )
        assert excluded.status_code == 200
        assert excluded.json()["total"] == 0

        invalid_status = await client.get(
            f"/api/v1/watches/{watch_id}/papers", params={"status": "BOGUS"}
        )
        assert invalid_status.status_code == 422

        invalid_limit = await client.get(
            f"/api/v1/watches/{watch_id}/papers", params={"limit": 201}
        )
        assert invalid_limit.status_code == 422

        invalid_offset = await client.get(
            f"/api/v1/watches/{watch_id}/papers", params={"offset": -1}
        )
        assert invalid_offset.status_code == 422

        long_query = await client.get(
            f"/api/v1/watches/{watch_id}/papers", params={"q": "x" * 201}
        )
        assert long_query.status_code == 422

        unknown_api = await client.get(f"/api/v1/watches/{missing_id}/papers")
        assert unknown_api.status_code == 404
        assert unknown_api.json() == {"code": "WATCH_NOT_FOUND"}

        assert (await client.get(f"/watches/{missing_id}")).status_code == 404
        assert (await client.get(f"/runs/{missing_id}")).status_code == 404
        assert (await client.get(f"/datasets/{missing_id}")).status_code == 404


@pytest.mark.asyncio
async def test_archived_watch_page_hides_actions(db_session):
    watch = Watch(
        name="Archived topic",
        question="Is it archived?",
        description="",
        sources=["openalex"],
        time_range={},
        schedule_json={},
        budget_json={},
        status="ARCHIVED",
    )
    db_session.add(watch)
    await db_session.flush()
    db_session.add(
        PlanVersion(
            watch_id=watch.id,
            version=1,
            status="VALIDATED",
            plan_json={"topic": "Archived topic"},
            validation_json={"valid": True, "errors": [], "warnings": []},
            pilot_json={"success": True},
        )
    )
    await db_session.commit()

    services = Services(
        settings=Settings(_env_file=None, deepseek_api_key="test"),
        gateway=E2EGateway(),
        connectors={},
    )
    app = create_app(services=services)
    app.dependency_overrides[get_session] = SessionOverride(db_session)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(f"/watches/{watch.id}")

    assert response.status_code == 200
    assert "ARCHIVED" in response.text
    assert "已归档" in response.text
    assert "data-action=" not in response.text
    assert "生成新计划" not in response.text
    assert "运行 Pilot" not in response.text
    assert "批准并激活" not in response.text
    assert "运行基线" not in response.text


@pytest.mark.asyncio
async def test_papers_api_orders_deterministically_and_prefers_primary_identifier(
    db_session,
):
    watch = Watch(
        name="Ordering topic",
        question="Does ordering work?",
        description="",
        sources=["openalex"],
        time_range={},
        schedule_json={},
        budget_json={},
        status="DRAFT",
    )
    db_session.add(watch)
    await db_session.flush()

    papers = [
        Paper(
            title="Beta newer",
            abstract="newer",
            publication_date=date(2025, 1, 1),
            venue=None,
            authors=["Ada"],
            url="https://example.org/newer",
        ),
        Paper(
            title="Zulu older",
            abstract="older",
            publication_date=date(2024, 1, 1),
            venue=None,
            authors=["Ada"],
            url=None,
        ),
        Paper(
            title="Alpha undated",
            abstract="undated",
            publication_date=None,
            venue=None,
            authors=[],
            url=None,
        ),
    ]
    for paper in papers:
        db_session.add(paper)
        await db_session.flush()
        db_session.add(
            WatchPaper(
                watch_id=watch.id,
                paper_id=paper.id,
                inclusion_status="INCLUDED",
            )
        )
    db_session.add(
        PaperIdentifier(
            paper_id=papers[0].id,
            namespace="doi",
            identifier="10.1000/secondary",
            is_primary=False,
        )
    )
    db_session.add(
        PaperIdentifier(
            paper_id=papers[0].id,
            namespace="doi",
            identifier="10.1000/primary",
            is_primary=True,
        )
    )
    await db_session.commit()

    services = Services(
        settings=Settings(_env_file=None, deepseek_api_key="test"),
        gateway=E2EGateway(),
        connectors={},
    )
    app = create_app(services=services)
    app.dependency_overrides[get_session] = SessionOverride(db_session)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(f"/api/v1/watches/{watch.id}/papers")

    assert response.status_code == 200
    body = response.json()
    assert [item["title"] for item in body["items"]] == [
        "Beta newer",
        "Zulu older",
        "Alpha undated",
    ]
    assert body["items"][0]["identifiers"]["doi"] == "10.1000/primary"
