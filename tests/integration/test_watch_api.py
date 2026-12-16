import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from researchflow.api.watches import Schedule, TimeRange, WatchCreate
from researchflow.db import get_session
from researchflow.main import create_app
from researchflow.models import Watch


class SessionOverride:
    def __init__(self, session):
        self.session = session

    async def __call__(self):
        yield self.session


class UnusedSession:
    def __getattr__(self, name):
        raise AssertionError("database session must not be used for validation-only requests")


class UnusedSessionOverride:
    async def __call__(self):
        yield UnusedSession()


def make_app(session=None):
    app = create_app()
    override = SessionOverride(session) if session is not None else UnusedSessionOverride()
    app.dependency_overrides[get_session] = override
    return app


VALID_WATCH = {
    "name": "valid watch",
    "question": "valid research question",
    "sources": ["openalex"],
}


@pytest.mark.asyncio
async def test_create_list_patch_and_archive_watch(db_session):
    app = make_app(db_session)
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
        assert patched.json()["budget"]["weekly_usd"] == 3.0
        assert patched.json()["budget"]["hard_stop"] is True

        archived = await client.delete(f"/api/v1/watches/{watch['id']}")
        assert archived.status_code == 202
        assert archived.json()["status"] == "ARCHIVED"


@pytest.mark.asyncio
async def test_partial_nested_patch_preserves_unsupplied_siblings(db_session):
    initial_schedule = {
        "frequency": "monthly",
        "day": "FRI",
        "time": "08:30",
        "timezone": "Asia/Shanghai",
        "catch_up": True,
    }
    initial_budget = {"weekly_usd": 5.0, "baseline_usd": 10.0, "hard_stop": False}
    initial_time_range = {"from": "2024-01-01", "to": "2025-01-01"}

    app = make_app(db_session)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/api/v1/watches",
            json={
                "name": "partial patch",
                "question": "partial nested patch preserves siblings",
                "sources": ["openalex"],
                "time_range": initial_time_range,
                "schedule": initial_schedule,
                "budget": initial_budget,
            },
        )
        assert created.status_code == 201
        watch = created.json()
        assert watch["time_range"] == initial_time_range
        assert watch["schedule"] == initial_schedule
        assert watch["budget"] == initial_budget

        budget_patch = await client.patch(
            f"/api/v1/watches/{watch['id']}",
            json={"budget": {"baseline_usd": 12.0}},
        )
        assert budget_patch.status_code == 200
        patched = budget_patch.json()
        assert patched["budget"] == {
            "weekly_usd": 5.0,
            "baseline_usd": 12.0,
            "hard_stop": False,
        }
        assert patched["schedule"] == initial_schedule
        assert patched["time_range"] == initial_time_range

        schedule_patch = await client.patch(
            f"/api/v1/watches/{watch['id']}",
            json={"schedule": {"time": "09:45", "day": "fri"}},
        )
        assert schedule_patch.status_code == 200
        patched = schedule_patch.json()
        assert patched["schedule"] == {
            "frequency": "monthly",
            "day": "FRI",
            "time": "09:45",
            "timezone": "Asia/Shanghai",
            "catch_up": True,
        }
        assert patched["budget"] == {
            "weekly_usd": 5.0,
            "baseline_usd": 12.0,
            "hard_stop": False,
        }
        assert patched["time_range"] == initial_time_range

        time_range_patch = await client.patch(
            f"/api/v1/watches/{watch['id']}",
            json={"time_range": {"to": "2025-06-30"}},
        )
        assert time_range_patch.status_code == 200
        patched = time_range_patch.json()
        assert patched["time_range"] == {"from": "2024-01-01", "to": "2025-06-30"}
        assert patched["schedule"] == {
            "frequency": "monthly",
            "day": "FRI",
            "time": "09:45",
            "timezone": "Asia/Shanghai",
            "catch_up": True,
        }

        null_reset = await client.patch(
            f"/api/v1/watches/{watch['id']}",
            json={"time_range": {"from": None}},
        )
        assert null_reset.status_code == 200
        assert null_reset.json()["time_range"] == {"from": None, "to": "2025-06-30"}


@pytest.mark.asyncio
async def test_patch_time_range_rejects_inverted_merged_range(db_session):
    initial_time_range = {"from": "2024-01-01", "to": "2025-01-01"}
    app = make_app(db_session)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/api/v1/watches",
            json={
                "name": "guard merged time range",
                "question": "merged time ranges must remain ordered",
                "sources": ["openalex"],
                "time_range": initial_time_range,
            },
        )
        assert created.status_code == 201
        watch = created.json()
        assert watch["time_range"] == initial_time_range

        rejected = await client.patch(
            f"/api/v1/watches/{watch['id']}",
            json={"time_range": {"from": "2026-01-01"}},
        )
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()["detail"]["code"] == "INVALID_TIME_RANGE"

    stored_range = await db_session.scalar(
        select(Watch.time_range).where(Watch.id == uuid.UUID(watch["id"]))
    )
    assert stored_range == initial_time_range


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"sources": ["openalex", "openalex"]}, id="duplicate-sources"),
        pytest.param({"sources": ["semantic_scholar"]}, id="unknown-source"),
        pytest.param(
            {"time_range": {"from": "2025-01-01", "to": "2024-01-01"}},
            id="inverted-time-range",
        ),
        pytest.param({"schedule": {"day": "FUNDAY"}}, id="invalid-day"),
        pytest.param({"schedule": {"day": "32"}}, id="invalid-day-of-month"),
        pytest.param({"schedule": {"day": "0"}}, id="invalid-day-zero"),
        pytest.param({"schedule": {"time": "24:00"}}, id="invalid-time-hours"),
        pytest.param({"schedule": {"time": "20:60"}}, id="invalid-time-minutes"),
        pytest.param({"schedule": {"time": "8:30"}}, id="invalid-time-format"),
        pytest.param({"schedule": {"timezone": "UTC"}}, id="unsupported-timezone"),
        pytest.param({"name": "   "}, id="blank-name"),
        pytest.param({"question": " \t "}, id="blank-question"),
        pytest.param({"budget": {"weekly_usd": "NaN"}}, id="nan-budget"),
        pytest.param({"budget": {"baseline_usd": "Infinity"}}, id="infinite-budget"),
        pytest.param({"budget": {"weekly_usd": -1}}, id="negative-budget"),
    ],
)
async def test_watch_create_rejects_invalid_payload(overrides):
    app = make_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/v1/watches", json={**VALID_WATCH, **overrides})
    assert response.status_code == 422, response.text


def test_schedule_validation_normalizes_and_accepts_valid_values():
    assert Schedule(frequency="daily", day="SUN", time="09:00").frequency == "daily"
    assert Schedule(day="fri").day == "FRI"
    assert Schedule(day="15").day == "15"
    assert Schedule(day="31").day == "31"
    assert Schedule(time="00:00").time == "00:00"
    assert Schedule(time="23:59").time == "23:59"
    assert TimeRange.model_validate({"from": "2024-01-01", "to": "2024-01-01"}).to is not None


def test_required_text_is_stripped_before_length_validation():
    watch = WatchCreate(name="  watch  ", question="  question  ", sources=["openalex"])
    assert watch.name == "watch"
    assert watch.question == "question"
