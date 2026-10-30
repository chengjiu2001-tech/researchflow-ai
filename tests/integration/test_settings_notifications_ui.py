import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from researchflow.config import Settings
from researchflow.db import get_session
from researchflow.enums import (
    JobStatus,
    NotificationKind,
    NotificationStatus,
    RunStatus,
)
from researchflow.main import create_app
from researchflow.models import (
    AppSettings,
    Digest,
    Job,
    Notification,
    PlanVersion,
    Run,
    Watch,
    utcnow,
)
from researchflow.runtime import Services
from researchflow.services.app_settings import get_or_create_app_settings


class SessionOverride:
    def __init__(self, session):
        self.session = session

    async def __call__(self):
        yield self.session


class FakeEmailSender:
    def __init__(self, *, configured=True):
        self.configured = configured
        self.emails = []

    @property
    def status(self):
        return SimpleNamespace(
            configured=self.configured,
            host="smtp.example.com" if self.configured else "",
            port=587,
            security="starttls",
            from_address="rf@example.com",
            missing=() if self.configured else ("SMTP_HOST", "SMTP_FROM"),
        )

    def send(self, email):
        self.emails.append(email)


def make_services(sender):
    return Services(
        settings=Settings(_env_file=None, app_base_url="http://test"),
        gateway=None,
        connectors={},
        email_sender=sender,
    )


def make_client(services, session):
    app = create_app(services=services)
    app.dependency_overrides[get_session] = SessionOverride(session)
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    )


def actionable_papers(count=21):
    return [
        {
            "paper_id": str(uuid.uuid4()),
            "watch_paper_id": str(uuid.uuid4()),
            "title": f"Paper {index:02d}",
            "authors": ["Ada", "Bob"],
            "publication_date": f"2026-10-{index:02d}",
            "venue": "Journal of Memory",
            "doi": f"10.1000/paper{index}",
            "arxiv_id": f"2401.{index:05d}",
            "url": f"https://example.org/paper/{index}",
            "effective_status": "INCLUDED",
            "rationale": "studies agent memory",
            "confidence_band": "HIGH",
        }
        for index in range(1, count + 1)
    ]


def make_content(watch, run, digest_id):
    return {
        "version": 1,
        "watch": {
            "id": str(watch.id),
            "name": watch.name,
            "question": watch.question,
        },
        "run": {
            "id": str(run.id),
            "mode": run.mode,
            "trigger_type": run.trigger_type,
            "status": run.status,
            "started_at": run.started_at.isoformat(),
            "finished_at": run.finished_at.isoformat(),
            "actual_cost_usd": "0.012300",
            "budget_limit_usd": "3.0000",
            "warnings": [
                {
                    "code": "SOURCE_SEARCH_FAILED",
                    "message": "openalex timeout",
                }
            ],
        },
        "counts": {
            "candidates": 25,
            "included": 21,
            "borderline": 0,
            "excluded": 3,
            "failed": 0,
            "pending": 1,
            "known_skipped": 40,
        },
        "actionable_papers": actionable_papers(),
        "sources": [
            {
                "source": "openalex",
                "status": "PARTIAL",
                "records_seen": 50,
                "records_new": 21,
                "records_known": 40,
                "coverage_gap": {
                    "reason": "PAGINATION_LIMIT_REACHED",
                    "error": "upstream 503",
                },
            }
        ],
        "budget": {
            "enabled": True,
            "period": "2026-10",
            "limit_usd": "30.00",
            "spent_usd": "2.10",
            "reserved_usd": "13.00",
            "committed_usd": "15.10",
            "available_usd": "14.90",
        },
        "links": {
            "watch": f"/watches/{watch.id}",
            "run": f"/runs/{run.id}",
            "review": f"/watches/{watch.id}/review",
            "papers": f"/watches/{watch.id}/papers",
            "dataset": None,
            "settings": "/settings",
            "digest": f"/digests/{digest_id}",
        },
    }


async def seed_digest_run(
    db_session,
    *,
    notification_status=NotificationStatus.FAILED.value,
    last_error="SMTP timeout",
):
    app_settings = await get_or_create_app_settings(db_session)
    app_settings.email_recipients_json = ["ops@example.com"]
    app_settings.notifications_started_at = utcnow() - timedelta(days=1)
    watch = Watch(
        name="Agent memory",
        question="How do agents remember?",
        sources=["openalex"],
        status="ACTIVE",
    )
    db_session.add(watch)
    await db_session.flush()
    plan = PlanVersion(
        watch_id=watch.id,
        version=1,
        status="VALIDATED",
        plan_json={},
    )
    db_session.add(plan)
    await db_session.flush()
    now = utcnow()
    run = Run(
        watch_id=watch.id,
        mode="DELTA",
        trigger_type="SCHEDULE",
        status=RunStatus.COMPLETED_WITH_WARNINGS.value,
        plan_version_id=plan.id,
        budget_limit_usd=Decimal("3.0000"),
        actual_cost_usd=Decimal("0.012300"),
        warnings_json=[
            {"code": "SOURCE_SEARCH_FAILED", "message": "openalex timeout"}
        ],
        started_at=now,
        finished_at=now,
    )
    db_session.add(run)
    await db_session.flush()
    digest_id = uuid.uuid4()
    digest = Digest(
        id=digest_id,
        watch_id=watch.id,
        run_id=run.id,
        dataset_version_id=None,
        content_json=make_content(watch, run, digest_id),
    )
    db_session.add(digest)
    await db_session.flush()
    notification = Notification(
        kind=NotificationKind.RUN_DIGEST.value,
        status=notification_status,
        event_key=f"run:{run.id}",
        watch_id=watch.id,
        run_id=run.id,
        digest_id=digest.id,
        recipients_json=["ops@example.com"],
        subject="ResearchFlow AI 检查摘要",
        body_text="plain body",
        body_html="<p>html body</p>",
        attempts=5,
        last_error=last_error,
        skip_reason=None,
        metadata_json={
            "trigger_reasons": ["RUN_SUMMARY", "RUN_ALERT"],
            "message_id": f"<{uuid.uuid4()}@researchflow.local>",
        },
    )
    db_session.add(notification)
    await db_session.commit()
    return watch, run, digest, notification, app_settings


async def seed_settings(db_session):
    app_settings = await get_or_create_app_settings(db_session)
    app_settings.email_recipients_json = ["ops@example.com"]
    await db_session.commit()
    return app_settings


@pytest.mark.asyncio
async def test_settings_page_saves_settings_test_email_and_budget_card(
    db_session,
):
    sender = FakeEmailSender()
    services = make_services(sender)

    async with make_client(services, db_session) as client:
        page = await client.get("/settings")
        assert page.status_code == 200
        assert "smtp.example.com" in page.text
        assert "已配置" in page.text
        assert "每轮运行摘要邮件" in page.text
        assert "即使本轮无新增" in page.text

        saved = await client.post(
            "/settings",
            data={
                "monthly_budget_enabled": "1",
                "monthly_budget_usd": "12.50",
                "email_recipients": "A@Example.com\nb@example.com",
                "digest_email_enabled": "1",
                "failure_alerts_enabled": "1",
                "budget_alerts_enabled": "1",
            },
        )
        assert saved.status_code == 303
        assert saved.headers["location"] == "/settings?saved=1"

        app_settings = await db_session.get(AppSettings, 1)
        assert app_settings is not None
        assert app_settings.monthly_budget_enabled is True
        assert app_settings.monthly_budget_usd == Decimal("12.50")
        assert [
            value.casefold() for value in app_settings.email_recipients_json
        ] == ["a@example.com", "b@example.com"]
        assert app_settings.digest_email_enabled is True
        assert app_settings.failure_alerts_enabled is True
        assert app_settings.budget_alerts_enabled is True

        index = await client.get("/")
        assert index.status_code == 200
        assert "月度预算" in index.text
        assert "12.50" in index.text

        test_sent = await client.post("/settings/test-email")
        assert test_sent.status_code == 303
        assert test_sent.headers["location"] == "/settings?test_sent=1"
        assert len(sender.emails) == 1
        assert [
            value.casefold() for value in sender.emails[0].recipients
        ] == ["a@example.com", "b@example.com"]

        sent_page = await client.get(test_sent.headers["location"])
        assert "测试邮件已发送" in sent_page.text

        too_soon = await client.post("/settings/test-email")
        assert too_soon.status_code == 303
        assert "test_error=TEST_EMAIL_TOO_SOON" in too_soon.headers["location"]
        error_page = await client.get(too_soon.headers["location"])
        assert "发送过于频繁" in error_page.text


@pytest.mark.asyncio
async def test_settings_page_rejects_invalid_values_without_saving(db_session):
    app_settings = await seed_settings(db_session)
    services = make_services(FakeEmailSender())

    async with make_client(services, db_session) as client:
        response = await client.post(
            "/settings",
            data={
                "monthly_budget_enabled": "1",
                "monthly_budget_usd": "0",
                "email_recipients": "bad-address",
            },
        )

    assert response.status_code == 422
    assert "收件人邮箱格式无效" in response.text
    assert "月度预算必须" in response.text
    await db_session.refresh(app_settings)
    assert app_settings.monthly_budget_usd == Decimal("30.00")
    assert app_settings.email_recipients_json == ["ops@example.com"]


@pytest.mark.asyncio
async def test_settings_page_shows_missing_smtp_configuration(db_session):
    await seed_settings(db_session)
    sender = FakeEmailSender(configured=False)
    services = make_services(sender)

    async with make_client(services, db_session) as client:
        page = await client.get("/settings")
        assert page.status_code == 200
        assert "未配置" in page.text
        assert "SMTP_HOST" in page.text
        assert "SMTP_FROM" in page.text

        attempted = await client.post("/settings/test-email")
        assert attempted.status_code == 303
        assert "test_error=SMTP_NOT_CONFIGURED" in attempted.headers["location"]
        error_page = await client.get(attempted.headers["location"])
        assert "SMTP 尚未配置完整" in error_page.text

    assert sender.emails == []


@pytest.mark.asyncio
async def test_notifications_page_and_retry_action(db_session):
    _, _, _, notification, _ = await seed_digest_run(db_session)
    services = make_services(FakeEmailSender())

    async with make_client(services, db_session) as client:
        page = await client.get("/notifications")
        assert page.status_code == 200
        assert "ResearchFlow AI 检查摘要" in page.text
        assert "运行摘要" in page.text
        assert "Agent memory" in page.text
        assert "失败（重试耗尽）" in page.text
        assert "SMTP timeout" in page.text
        assert f"/notifications/{notification.id}/retry" in page.text

        retried = await client.post(
            f"/notifications/{notification.id}/retry"
        )
        assert retried.status_code == 200
        assert retried.json()["status"] == NotificationStatus.PENDING.value

        unknown = await client.post(f"/notifications/{uuid.uuid4()}/retry")
        assert unknown.status_code == 404
        assert unknown.json()["code"] == "NOTIFICATION_NOT_FOUND"

    await db_session.refresh(notification)
    assert notification.status == NotificationStatus.PENDING.value
    assert notification.last_error is None
    job = await db_session.scalar(select(Job))
    assert job is not None
    assert job.kind == "send_email"
    assert job.status == JobStatus.PENDING.value
    assert job.payload == {"notification_id": str(notification.id)}


@pytest.mark.asyncio
async def test_digest_run_and_watch_pages_link_summary(db_session):
    watch, run, digest, _notification, _ = await seed_digest_run(db_session)
    services = make_services(FakeEmailSender())

    async with make_client(services, db_session) as client:
        page = await client.get(f"/digests/{digest.id}")
        assert page.status_code == 200
        assert "Agent memory" in page.text
        assert "Paper 21" in page.text
        assert "https://doi.org/10.1000/paper21" in page.text
        assert "https://arxiv.org/abs/2401.00021" in page.text
        assert "SOURCE_SEARCH_FAILED" in page.text
        assert "upstream 503" in page.text
        assert f'href="/runs/{run.id}"' in page.text
        assert 'href="/settings"' in page.text

        missing = await client.get(f"/digests/{uuid.uuid4()}")
        assert missing.status_code == 404

        run_page = await client.get(f"/runs/{run.id}")
        assert run_page.status_code == 200
        assert f'href="/digests/{digest.id}"' in run_page.text
        assert "失败（重试耗尽）" in run_page.text
        assert "SMTP timeout" in run_page.text

        watch_page = await client.get(f"/watches/{watch.id}")
        assert watch_page.status_code == 200
        assert f'href="/digests/{digest.id}"' in watch_page.text
