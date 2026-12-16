import asyncio
import smtplib
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from researchflow.config import Settings
from researchflow.enums import (
    JobStatus,
    NotificationKind,
    NotificationStatus,
    RunStatus,
)
from researchflow.models import (
    Digest,
    Job,
    Notification,
    PlanVersion,
    Run,
    Watch,
    utcnow,
)
from researchflow.services.app_settings import get_or_create_app_settings
from researchflow.services.digests import RUN_ALERT, RUN_SUMMARY
from researchflow.services.notifications import (
    NotificationError,
    create_run_notification,
    retry_notification,
    send_notification,
    send_test_email,
)


class FakeEmailSender:
    def __init__(self, *, configured=True, error=None):
        self.configured = configured
        self.error = error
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
        if self.error is not None:
            raise self.error
        self.emails.append(email)


def make_services(sender):
    return SimpleNamespace(
        settings=Settings(
            _env_file=None,
            app_base_url="http://127.0.0.1:8000",
        ),
        email_sender=sender,
    )


def make_content(watch, run, status):
    return {
        "version": 1,
        "watch": {
            "id": str(watch.id),
            "name": watch.name,
            "question": watch.question,
        },
        "run": {
            "id": str(run.id),
            "mode": "DELTA",
            "trigger_type": "SCHEDULE",
            "status": status,
            "started_at": run.started_at.isoformat(),
            "finished_at": run.finished_at.isoformat(),
            "actual_cost_usd": "0.012300",
            "budget_limit_usd": "3.0000",
            "warnings": [{"code": "SOURCE_SEARCH_FAILED", "message": "raw"}],
        },
        "counts": {
            "candidates": 1,
            "included": 1,
            "borderline": 0,
            "excluded": 0,
            "failed": 0,
            "pending": 0,
            "known_skipped": 2,
        },
        "actionable_papers": [
            {
                "paper_id": "paper-1",
                "watch_paper_id": "wp-1",
                "title": "Included paper",
                "authors": ["Ada"],
                "publication_date": "2026-10-01",
                "venue": "Venue",
                "doi": None,
                "arxiv_id": "2501.00001",
                "url": "https://example.org/paper",
                "effective_status": "INCLUDED",
                "rationale": "fits",
                "confidence_band": "HIGH",
            }
        ],
        "sources": [
            {
                "source": "openalex",
                "status": "PARTIAL",
                "records_seen": 2,
                "records_new": 1,
                "records_known": 2,
                "coverage_gap": {"reason": "PAGINATION_LIMIT_REACHED"},
            }
        ],
        "budget": {
            "enabled": True,
            "period": "2026-10",
            "limit_usd": "30.00",
            "spent_usd": "0.00",
            "reserved_usd": "0.00",
            "committed_usd": "0.00",
            "available_usd": "30.00",
        },
        "links": {
            "watch": f"/watches/{watch.id}",
            "run": f"/runs/{run.id}",
            "review": f"/watches/{watch.id}/review",
            "papers": f"/watches/{watch.id}/papers",
            "dataset": None,
            "settings": "/settings",
            "digest": "/digests/digest-1",
        },
    }


async def seed_run(session, status=RunStatus.COMPLETED_WITH_WARNINGS.value):
    now = utcnow()
    watch = Watch(
        name="Agent memory",
        question="How do agents remember?",
        sources=["openalex"],
    )
    session.add(watch)
    await session.flush()
    plan = PlanVersion(
        watch_id=watch.id,
        version=1,
        status="VALIDATED",
        plan_json={},
    )
    session.add(plan)
    await session.flush()
    run = Run(
        watch_id=watch.id,
        mode="DELTA",
        trigger_type="SCHEDULE",
        status=status,
        plan_version_id=plan.id,
        budget_limit_usd=3,
        actual_cost_usd=0.0123,
        warnings_json=[{"code": "SOURCE_SEARCH_FAILED", "message": "raw"}],
        started_at=now,
        finished_at=now,
    )
    session.add(run)
    await session.flush()
    content = make_content(watch, run, status)
    digest = Digest(
        watch_id=watch.id,
        run_id=run.id,
        content_json=content,
    )
    session.add(digest)
    app_settings = await get_or_create_app_settings(session)
    app_settings.email_recipients_json = ["current@example.com"]
    await session.commit()
    return watch, run, digest, app_settings


async def add_run_notification(
    session,
    watch,
    run,
    digest,
    *,
    status=NotificationStatus.PENDING.value,
    reasons=None,
    recipients=None,
):
    notification = Notification(
        kind=NotificationKind.RUN_DIGEST.value,
        status=status,
        event_key=f"run:{run.id}",
        watch_id=watch.id,
        run_id=run.id,
        digest_id=digest.id,
        recipients_json=recipients or ["snapshot@example.com"],
        subject="[ResearchFlow] Agent memory：1 纳入、0 待审核",
        body_text="text body",
        body_html="<p>html body</p>",
        attempts=0,
        metadata_json={"trigger_reasons": reasons or [RUN_SUMMARY]},
    )
    session.add(notification)
    await session.flush()
    return notification


def send_email_job(notification, *, attempts=1, max_attempts=5):
    return Job(
        kind="send_email",
        payload={"notification_id": str(notification.id)},
        attempts=attempts,
        max_attempts=max_attempts,
    )


async def test_create_run_notification_adds_notification_and_job_without_commit(
    db_session,
    db_factory,
):
    _, run, digest, app_settings = await seed_run(db_session)
    sender = FakeEmailSender()

    notification = await create_run_notification(
        db_session,
        digest=digest,
        run=run,
        content=digest.content_json,
        services=make_services(sender),
        app_settings=app_settings,
    )

    assert notification is not None
    assert notification.status == NotificationStatus.PENDING.value
    assert notification.kind == NotificationKind.RUN_DIGEST.value
    assert notification.event_key == f"run:{run.id}"
    assert notification.recipients_json == ["current@example.com"]
    assert notification.metadata_json["trigger_reasons"] == [
        RUN_SUMMARY,
        RUN_ALERT,
    ]
    assert notification.metadata_json["message_id"] == (
        f"<{notification.id}@researchflow.local>"
    )
    async with db_factory() as other:
        assert await other.scalar(select(Notification)) is None
    await db_session.commit()
    job = await db_session.scalar(
        select(Job).where(Job.kind == "send_email")
    )
    assert job is not None
    assert job.payload == {"notification_id": str(notification.id)}
    assert job.max_attempts == 5


async def test_create_run_notification_returns_none_when_triggers_are_disabled(
    db_session,
):
    _, run, digest, app_settings = await seed_run(db_session)
    app_settings.digest_email_enabled = False
    app_settings.failure_alerts_enabled = False
    await db_session.commit()

    notification = await create_run_notification(
        db_session,
        digest=digest,
        run=run,
        content=digest.content_json,
        services=make_services(FakeEmailSender()),
        app_settings=app_settings,
    )

    assert notification is None
    assert await db_session.scalar(select(Job)) is None


async def test_create_run_notification_skips_smtp_not_configured(db_session):
    _, run, digest, app_settings = await seed_run(db_session)
    sender = FakeEmailSender(configured=False)

    notification = await create_run_notification(
        db_session,
        digest=digest,
        run=run,
        content=digest.content_json,
        services=make_services(sender),
        app_settings=app_settings,
    )
    await db_session.commit()

    assert notification is not None
    assert notification.status == NotificationStatus.SKIPPED.value
    assert notification.skip_reason == "SMTP_NOT_CONFIGURED"
    assert await db_session.scalar(select(Job)) is None


async def test_create_run_notification_ignores_cancelled_run(db_session):
    _, run, digest, app_settings = await seed_run(
        db_session, RunStatus.CANCELLED.value
    )
    app_settings.email_recipients_json = ["current@example.com"]
    await db_session.commit()

    notification = await create_run_notification(
        db_session,
        digest=digest,
        run=run,
        content=digest.content_json,
        services=make_services(FakeEmailSender()),
        app_settings=app_settings,
    )

    assert notification is None


async def test_send_notification_uses_current_recipients_and_marks_sent(db_session):
    watch, run, digest, app_settings = await seed_run(db_session)
    notification = await add_run_notification(
        db_session,
        watch,
        run,
        digest,
        recipients=["old@example.com"],
    )
    app_settings.email_recipients_json = ["new@example.com"]
    job = send_email_job(notification)
    db_session.add(job)
    await db_session.commit()
    sender = FakeEmailSender()

    await send_notification(db_session, job, make_services(sender))

    stored = await db_session.scalar(
        select(Notification)
        .where(Notification.id == notification.id)
        .execution_options(populate_existing=True)
    )
    assert stored is not None
    assert stored.status == NotificationStatus.SENT.value
    assert stored.attempts == 1
    assert stored.sent_at is not None
    assert stored.last_error is None
    assert sender.emails[0].recipients == ("new@example.com",)
    assert sender.emails[0].message_id == (
        f"<{notification.id}@researchflow.local>"
    )


async def test_send_notification_skips_when_triggers_are_now_disabled(db_session):
    watch, run, digest, app_settings = await seed_run(db_session)
    app_settings.digest_email_enabled = False
    notification = await add_run_notification(
        db_session, watch, run, digest, reasons=[RUN_SUMMARY]
    )
    job = send_email_job(notification)
    db_session.add(job)
    await db_session.commit()
    sender = FakeEmailSender()

    await send_notification(db_session, job, make_services(sender))

    stored = await db_session.get(Notification, notification.id)
    assert stored is not None
    assert stored.status == NotificationStatus.SKIPPED.value
    assert stored.skip_reason == "ALERTS_DISABLED"
    assert stored.attempts == 0
    assert sender.emails == []


async def test_budget_alert_send_skips_when_budget_alerts_disabled(db_session):
    _, _, _, app_settings = await seed_run(db_session)
    app_settings.budget_alerts_enabled = False
    notification = Notification(
        kind=NotificationKind.BUDGET_ALERT.value,
        status=NotificationStatus.PENDING.value,
        event_key="budget:2026-10:100",
        recipients_json=["snapshot@example.com"],
        subject="budget alert",
        body_text="text",
        body_html="<p>html</p>",
        attempts=0,
        metadata_json={"threshold": 100},
    )
    db_session.add(notification)
    await db_session.flush()
    job = send_email_job(notification)
    db_session.add(job)
    await db_session.commit()
    sender = FakeEmailSender()

    await send_notification(db_session, job, make_services(sender))

    stored = await db_session.get(Notification, notification.id)
    assert stored is not None
    assert stored.status == NotificationStatus.SKIPPED.value
    assert stored.skip_reason == "ALERTS_DISABLED"
    assert sender.emails == []


async def test_send_failure_returns_to_pending_then_becomes_failed(db_session):
    watch, run, digest, _ = await seed_run(db_session)
    notification = await add_run_notification(db_session, watch, run, digest)
    job = send_email_job(notification, attempts=1, max_attempts=3)
    db_session.add(job)
    await db_session.commit()
    sender = FakeEmailSender(
        error=smtplib.SMTPConnectError(421, "connection refused")
    )
    services = make_services(sender)

    with pytest.raises(smtplib.SMTPConnectError):
        await send_notification(db_session, job, services)

    stored = await db_session.scalar(
        select(Notification)
        .where(Notification.id == notification.id)
        .execution_options(populate_existing=True)
    )
    assert stored is not None
    assert stored.status == NotificationStatus.PENDING.value
    assert stored.attempts == 1
    assert stored.last_error == "SMTP_CONNECT_FAILED"

    job.attempts = 2
    job.max_attempts = 2
    await db_session.commit()
    with pytest.raises(smtplib.SMTPConnectError):
        await send_notification(db_session, job, services)

    stored = await db_session.scalar(
        select(Notification)
        .where(Notification.id == notification.id)
        .execution_options(populate_existing=True)
    )
    assert stored is not None
    assert stored.status == NotificationStatus.FAILED.value
    assert stored.attempts == 2
    assert stored.last_error == "SMTP_CONNECT_FAILED"
    assert sender.emails == []


async def test_retry_notification_guards_and_creates_one_new_job(db_session):
    watch, run, digest, _ = await seed_run(db_session)
    notification = await add_run_notification(
        db_session,
        watch,
        run,
        digest,
        status=NotificationStatus.FAILED.value,
        reasons=[RUN_ALERT],
    )
    await db_session.commit()
    services = make_services(FakeEmailSender())

    retried = await retry_notification(db_session, notification.id, services)
    assert retried.status == NotificationStatus.PENDING.value
    assert retried.skip_reason is None
    assert retried.last_error is None
    jobs = list(
        await db_session.scalars(select(Job).where(Job.kind == "send_email"))
    )
    assert len(jobs) == 1
    assert jobs[0].max_attempts == 5

    with pytest.raises(NotificationError) as exc_info:
        await retry_notification(db_session, notification.id, services)
    assert exc_info.value.code == "RETRY_ALREADY_QUEUED"

    retried.status = NotificationStatus.SENT.value
    await db_session.commit()
    with pytest.raises(NotificationError) as exc_info:
        await retry_notification(db_session, notification.id, services)
    assert exc_info.value.code == "NOTIFICATION_ALREADY_SENT"

    retried.status = NotificationStatus.FAILED.value
    jobs[0].status = JobStatus.PENDING.value
    await db_session.commit()
    with pytest.raises(NotificationError) as exc_info:
        await retry_notification(db_session, notification.id, services)
    assert exc_info.value.code == "RETRY_ALREADY_QUEUED"

    jobs[0].status = JobStatus.SUCCEEDED.value
    await db_session.commit()
    retried = await retry_notification(db_session, notification.id, services)
    assert retried.status == NotificationStatus.PENDING.value
    jobs = list(
        await db_session.scalars(select(Job).where(Job.kind == "send_email"))
    )
    assert len(jobs) == 2


async def test_manual_retry_succeeds_after_recipients_are_configured(db_session):
    watch, run, digest, app_settings = await seed_run(db_session)
    app_settings.email_recipients_json = []
    await db_session.commit()
    notification = await create_run_notification(
        db_session,
        digest=digest,
        run=run,
        content=digest.content_json,
        services=make_services(FakeEmailSender()),
        app_settings=app_settings,
    )
    await db_session.commit()
    assert notification is not None
    assert notification.status == NotificationStatus.SKIPPED.value
    assert notification.skip_reason == "NO_RECIPIENTS"

    app_settings.email_recipients_json = ["fixed@example.com"]
    await db_session.commit()
    services = make_services(FakeEmailSender())
    retried = await retry_notification(db_session, notification.id, services)
    assert retried.status == NotificationStatus.PENDING.value
    job = await db_session.scalar(select(Job).where(Job.kind == "send_email"))
    assert job is not None

    await send_notification(db_session, job, services)
    stored = await db_session.get(Notification, notification.id)
    assert stored is not None
    assert stored.status == NotificationStatus.SENT.value
    assert services.email_sender.emails[0].recipients == ("fixed@example.com",)


async def test_test_email_success_and_cooldown(db_session):
    _, _, _, app_settings = await seed_run(db_session)
    sender = FakeEmailSender()
    services = make_services(sender)

    await send_test_email(db_session, services)
    assert len(sender.emails) == 1
    assert sender.emails[0].subject == "[ResearchFlow] 测试邮件"
    assert app_settings.last_test_email_at is not None
    assert list(await db_session.scalars(select(Notification))) == []

    with pytest.raises(NotificationError) as exc_info:
        await send_test_email(db_session, services)
    assert exc_info.value.code == "TEST_EMAIL_TOO_SOON"
    assert len(sender.emails) == 1


async def test_concurrent_test_emails_send_only_once(db_session, db_factory):
    await seed_run(db_session)
    sender = FakeEmailSender()
    services = make_services(sender)

    async def attempt():
        async with db_factory() as session:
            try:
                await send_test_email(session, services)
            except NotificationError as exc:
                return exc.code
            return "SENT"

    results = await asyncio.gather(attempt(), attempt())
    assert sorted(results) == ["SENT", "TEST_EMAIL_TOO_SOON"]
    assert len(sender.emails) == 1


async def test_test_email_failure_still_starts_cooldown(db_session):
    _, _, _, app_settings = await seed_run(db_session)
    sender = FakeEmailSender(error=RuntimeError("RAW_SMTP_SECRET"))
    services = make_services(sender)

    with pytest.raises(NotificationError) as exc_info:
        await send_test_email(db_session, services)
    assert exc_info.value.code == "TEST_EMAIL_FAILED"
    assert "RAW_SMTP_SECRET" not in str(exc_info.value)
    assert app_settings.last_test_email_at is not None

    with pytest.raises(NotificationError) as exc_info:
        await send_test_email(db_session, make_services(FakeEmailSender()))
    assert exc_info.value.code == "TEST_EMAIL_TOO_SOON"
