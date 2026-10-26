import pytest
from httpx import ASGITransport, AsyncClient

from researchflow.db import get_session
from researchflow.main import create_app


class SessionOverride:
    def __init__(self, session):
        self.session = session

    async def __call__(self):
        yield self.session


@pytest.mark.asyncio
async def test_create_list_patch_and_archive_watch(db_session):
    app = create_app()
    app.dependency_overrides[get_session] = SessionOverride(db_session)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/watches",
            json={
                "name": "LLM Agent 长期记忆",
                "question": "2024年以来 LLM Agent 长期记忆机制的研究",
                "description": "关注记忆架构",
                "sources": ["openalex", "arxiv"],
                "time_range": {"from": "2024-01-01", "to": None},
                "schedule": {
                    "frequency": "weekly",
                    "day": "SUN",
                    "time": "20:00",
                    "timezone": "Asia/Shanghai",
                    "catch_up": False,
                },
                "budget": {"weekly_usd": 3.0, "baseline_usd": 10.0, "hard_stop": True},
            },
        )
        assert response.status_code == 201
        watch = response.json()
        assert watch["status"] == "DRAFT"
        assert watch["sources"] == ["openalex", "arxiv"]

        listing = await client.get("/api/v1/watches")
        assert listing.status_code == 200
        assert len(listing.json()["items"]) == 1

        detail = await client.get(f"/api/v1/watches/{watch['id']}")
        assert detail.status_code == 200
        assert detail.json()["name"] == "LLM Agent 长期记忆"

        patched = await client.patch(
            f"/api/v1/watches/{watch['id']}",
            json={"description": "更新后的描述", "budget": {"baseline_usd": 12.0}},
        )
        assert patched.status_code == 200
        assert patched.json()["description"] == "更新后的描述"
        assert patched.json()["budget"]["baseline_usd"] == 12.0

        archived = await client.delete(f"/api/v1/watches/{watch['id']}")
        assert archived.status_code == 202
        assert archived.json()["status"] == "ARCHIVED"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sources",
    [
        pytest.param(["openalex", "openalex"], id="duplicate-sources"),
        pytest.param(["semantic_scholar"], id="unknown-source"),
    ],
)
async def test_watch_rejects_unknown_source_and_duplicate_sources(db_session, sources):
    app = create_app()
    app.dependency_overrides[get_session] = SessionOverride(db_session)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/watches",
            json={
                "name": "bad",
                "question": "bad",
                "sources": sources,
                "time_range": {"from": None, "to": None},
                "schedule": {},
                "budget": {},
            },
        )
    assert response.status_code == 422
