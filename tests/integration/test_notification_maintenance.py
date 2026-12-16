from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from researchflow import worker as worker_module
from researchflow.config import Settings
from researchflow.enums import NotificationKind, NotificationStatus, RunStatus
from researchflow.models import (
    Digest,
    Job,
    Notification,
    Paper,
    PlanVersion,
    Run,
    RunPaper,
    Watch,
    utcnow,
)
from researchflow.services import notifications as notification_module
from researchflow.services.app_settings import get_or_create_app_settings
from researchflow.services.notifications import (
    cleanup_disconnected_notifications,
    ensure_budget_alerts,
    process_missing_digests,
    run_notification_maintenance,
)


class FakeEmailSender:
    def __init__(self, *, configured=True):
        self.configured = configured
        self.emails = []

    def send(self, email):
        self.emails.append(email)


def make_services(sender):
    return SimpleNamespace(
        settings=Settings(
            _env_file=None,
            app_base_url="http://127.0.0.1:8000",
        ),
        email_sender=sender,
    )


async def configure_notifications(
    session,
    *,
    started=None,
    monthly_budget=Decimal("30.00"),
):
    app_settings = await get_or_create_app_settings(session)
    app_settings.email_recipients_json = ["ops@example.com"]
    app_settings.notifications_started_at = (
        started or utcnow() - timedelta(hours=1)
    )
    app_settings.monthly_budget_enabled = True
    app_settings.monthly_budget_usd = monthly_budget
    app_settings.digest_email_enabled = True
    app_settings.failure_alerts_enabled = True
    app_settings.budget_alerts_enabled = True
    await session.commit()
    return app_settings


async def seed_watch_plan(session):
    watch = Watch(
        name="Agent memory",
        question="How do agents remember?",
        sources=[],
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
    return watch, plan


async def add_run(
    session,
    watch,
    plan,
    *,
    status,
    finished_at=None,
    warnings=None,
    budget=Decimal("3.0"),
):
    run = Run(
        watch_id=watch.id,
        mode="DELTA",
        trigger_type="SCHEDULE",
        status=status,
        plan_version_id=plan.id,
        budget_limit_usd=budget,
        actual_cost_usd=0,
        warnings_json=warnings or [],
        started_at=finished_at or utcnow(),
        finished_at=finished_at,
    )
    session.add(run)
    await session.flush()
    return run


async def add_included_paper(session, run):
    paper = Paper(title="Included paper", authors=[], abstract="abstract")
    session.add(paper)
    await session.flush()
    session.add(
        RunPaper(
            run_id=run.id,
            paper_id=paper.id,
            screening_status="INCLUDED",
        )
    )
    await session.flush()


def fixed_now():
    return datetime(2026, 10, 15, 12, 0, tzinfo=UTC)


async def test_missing_digest_creates_digest_notification_and_job(db_session):
    await configure_notifications(db_session)
    watch, plan = await seed_watch_plan(db_session)
    run = await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.COMPLETED.value,
        finished_at=utcnow(),
    )
    await add_included_paper(db_session, run)
    await db_session.commit()
    services = make_services(FakeEmailSender())

    created = await process_missing_digests(db_session, services)
    assert created == 1

    digest = await db_session.scalar(select(Digest))
    assert digest is not None
    assert digest.run_id == run.id
    assert digest.content_json["counts"]["included"] == 1
    assert digest.content_json["links"]["digest"] == f"/digests/{digest.id}"
    notification = await db_session.scalar(select(Notification))
    assert notification is not None
    assert notification.digest_id == digest.id
    assert notification.status == NotificationStatus.PENDING.value
    assert notification.event_key == f"run:{run.id}"
    job = await db_session.scalar(select(Job))
    assert job is not None
    assert job.kind == "send_email"
    assert job.payload == {"notification_id": str(notification.id)}
    assert job.max_attempts == 5

    again = await process_missing_digests(db_session, services)
    assert again == 0
    assert len(list(await db_session.scalars(select(Digest)))) == 1
    assert len(list(await db_session.scalars(select(Notification)))) == 1
    assert len(list(await db_session.scalars(select(Job)))) == 1


async def test_missing_digest_respects_cutoff_and_notifies_empty_run(
    db_session,
):
    cutoff = utcnow() - timedelta(minutes=10)
    await configure_notifications(db_session, started=cutoff)
    watch, plan = await seed_watch_plan(db_session)
    old_run = await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.COMPLETED.value,
        finished_at=cutoff - timedelta(minutes=1),
    )
    new_run = await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.COMPLETED.value,
        finished_at=utcnow(),
        warnings=[],
    )
    await db_session.commit()

    created = await process_missing_digests(
        db_session, make_services(FakeEmailSender())
    )

    assert created == 1
    digest = await db_session.scalar(select(Digest))
    assert digest is not None
    assert digest.run_id == new_run.id
    assert digest.run_id != old_run.id
    notification = await db_session.scalar(select(Notification))
    assert notification is not None
    assert notification.run_id == new_run.id
    assert notification.metadata_json["trigger_reasons"] == ["RUN_SUMMARY"]
    assert notification.metadata_json["included"] == 0
    assert notification.metadata_json["excluded"] == 0
    job = await db_session.scalar(select(Job))
    assert job is not None
    assert job.payload == {"notification_id": str(notification.id)}


async def test_missing_digest_limit_orders_failures_and_notifies_each_once(
    db_session,
):
    await configure_notifications(db_session)
    watch, plan = await seed_watch_plan(db_session)
    now = utcnow()
    first = await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.FAILED.value,
        finished_at=now - timedelta(minutes=2),
    )
    second = await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.FAILED.value,
        finished_at=now - timedelta(minutes=1),
    )
    await db_session.commit()
    services = make_services(FakeEmailSender())

    assert await process_missing_digests(db_session, services, limit=1) == 1
    notifications = list(await db_session.scalars(select(Notification)))
    assert len(notifications) == 1
    assert notifications[0].run_id == first.id
    assert notifications[0].metadata_json["trigger_reasons"] == [
        "RUN_SUMMARY",
        "RUN_ALERT",
    ]

    assert await process_missing_digests(db_session, services, limit=1) == 1
    notifications = list(
        await db_session.scalars(
            select(Notification).order_by(Notification.created_at)
        )
    )
    assert len(notifications) == 2
    assert {item.run_id for item in notifications} == {first.id, second.id}
    assert len(list(await db_session.scalars(select(Digest)))) == 2
    assert len(list(await db_session.scalars(select(Job)))) == 2


async def test_budget_alert_crosses_to_100_without_late_80(db_session):
    await configure_notifications(db_session, monthly_budget=Decimal("10.00"))
    watch, plan = await seed_watch_plan(db_session)
    run = await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.SCREENING.value,
        budget=Decimal("10.00"),
    )
    await db_session.commit()
    services = make_services(FakeEmailSender())
    now = fixed_now()

    created = await ensure_budget_alerts(db_session, services, now=now)
    assert created is not None
    assert created.event_key == "budget:2026-10:100"
    assert created.kind == NotificationKind.BUDGET_ALERT.value
    assert created.status == NotificationStatus.PENDING.value
    assert created.metadata_json["threshold"] == 100
    assert await ensure_budget_alerts(db_session, services, now=now) is None

    run.budget_limit_usd = Decimal("8.50")
    await db_session.commit()
    assert await ensure_budget_alerts(db_session, services, now=now) is None
    assert len(list(await db_session.scalars(select(Notification)))) == 1


async def test_budget_alert_creates_80_then_100_once(db_session):
    await configure_notifications(db_session, monthly_budget=Decimal("10.00"))
    watch, plan = await seed_watch_plan(db_session)
    run = await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.SCREENING.value,
        budget=Decimal("8.50"),
    )
    await db_session.commit()
    services = make_services(FakeEmailSender())
    now = fixed_now()

    first = await ensure_budget_alerts(db_session, services, now=now)
    assert first is not None
    assert first.event_key == "budget:2026-10:80"
    assert await ensure_budget_alerts(db_session, services, now=now) is None

    run.budget_limit_usd = Decimal("10.00")
    await db_session.commit()
    second = await ensure_budget_alerts(db_session, services, now=now)
    assert second is not None
    assert second.event_key == "budget:2026-10:100"
    assert await ensure_budget_alerts(db_session, services, now=now) is None
    assert len(list(await db_session.scalars(select(Notification)))) == 2
    assert len(list(await db_session.scalars(select(Job)))) == 2


async def test_budget_alert_toggle_and_month_reset(db_session):
    await configure_notifications(db_session, monthly_budget=Decimal("10.00"))
    watch, plan = await seed_watch_plan(db_session)
    run = await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.SCREENING.value,
        budget=Decimal("9.00"),
    )
    app_settings = await get_or_create_app_settings(db_session)
    app_settings.budget_alerts_enabled = False
    await db_session.commit()
    services = make_services(FakeEmailSender())
    october = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)
    november = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)

    assert await ensure_budget_alerts(db_session, services, now=october) is None
    app_settings.budget_alerts_enabled = True
    await db_session.commit()
    first = await ensure_budget_alerts(db_session, services, now=october)
    assert first is not None
    assert first.event_key == "budget:2026-10:80"

    run.status = RunStatus.COMPLETED.value
    run.finished_at = utcnow()
    next_run = await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.SCREENING.value,
        budget=Decimal("9.00"),
    )
    await db_session.commit()

    second = await ensure_budget_alerts(db_session, services, now=november)
    assert second is not None
    assert second.event_key == "budget:2026-11:80"
    assert next_run.id != run.id


async def test_budget_alert_creation_skips_smtp_and_does_not_queue(db_session):
    await configure_notifications(db_session, monthly_budget=Decimal("10.00"))
    watch, plan = await seed_watch_plan(db_session)
    await add_run(
        db_session,
        watch,
        plan,
        status=RunStatus.SCREENING.value,
        budget=Decimal("9.00"),
    )
    await db_session.commit()

    created = await ensure_budget_alerts(
        db_session,
        make_services(FakeEmailSender(configured=False)),
        now=fixed_now(),
    )

    assert created is not None
    assert created.status == NotificationStatus.SKIPPED.value
    assert created.skip_reason == "SMTP_NOT_CONFIGURED"
    assert await db_session.scalar(select(Job)) is None


async def test_cleanup_marks_only_stale_notifications_without_active_jobs(
    db_session,
):
    now = utcnow()
    old = now - timedelta(minutes=6)
    recent = now - timedelta(minutes=1)

    async def add_notification(
        key,
        status,
        updated_at,
        *,
        job_status=None,
    ):
        notification = Notification(
            kind=NotificationKind.BUDGET_ALERT.value,
            status=status,
            event_key=key,
            recipients_json=["ops@example.com"],
            subject="subject",
            body_text="text",
            body_html="<p>html</p>",
            attempts=0,
            metadata_json={},
            created_at=updated_at,
            updated_at=updated_at,
        )
        db_session.add(notification)
        await db_session.flush()
        if job_status is not None:
            db_session.add(
                Job(
                    kind="send_email",
                    status=job_status,
                    payload={"notification_id": str(notification.id)},
                )
            )
        return notification

    stale_pending = await add_notification(
        "stale-pending", NotificationStatus.PENDING.value, old
    )
    stale_sending = await add_notification(
        "stale-sending", NotificationStatus.SENDING.value, old
    )
    active_pending = await add_notification(
        "active-pending",
        NotificationStatus.PENDING.value,
        old,
        job_status="PENDING",
    )
    active_running = await add_notification(
        "active-running",
        NotificationStatus.SENDING.value,
        old,
        job_status="RUNNING",
    )
    recent_pending = await add_notification(
        "recent-pending", NotificationStatus.PENDING.value, recent
    )
    stale_sent = await add_notification(
        "stale-sent", NotificationStatus.SENT.value, old
    )
    await db_session.commit()

    cleaned = await cleanup_disconnected_notifications(db_session, now=now)

    assert cleaned == 2
    for notification in (stale_pending, stale_sending):
        assert notification.status == NotificationStatus.FAILED.value
        assert notification.last_error == "DELIVERY_INTERRUPTED"
    for notification in (active_pending, active_running, recent_pending):
        assert notification.status in {
            NotificationStatus.PENDING.value,
            NotificationStatus.SENDING.value,
        }
        assert notification.last_error is None
    assert stale_sent.status == NotificationStatus.SENT.value


async def test_notification_maintenance_continues_after_step_failure(
    db_factory,
    monkeypatch,
):
    calls = []

    async def fail_digests(session, services, *, limit=20):
        raise RuntimeError("digest failure")

    async def fake_budget(session, services, *, now=None):
        calls.append("budget")

    async def fake_cleanup(session, *, now=None):
        calls.append("cleanup")

    monkeypatch.setattr(
        notification_module, "process_missing_digests", fail_digests
    )
    monkeypatch.setattr(
        notification_module, "ensure_budget_alerts", fake_budget
    )
    monkeypatch.setattr(
        notification_module,
        "cleanup_disconnected_notifications",
        fake_cleanup,
    )

    await run_notification_maintenance(
        db_factory,
        make_services(FakeEmailSender()),
        now=utcnow(),
        digest_limit=5,
    )

    assert calls == ["budget", "cleanup"]


async def test_run_maintenance_propagates_orphan_recovery_failure(
    db_factory,
    monkeypatch,
):
    calls = []

    async def fail_recovery(session_factory=None):
        raise RuntimeError("recovery failed")

    async def fake_notification_maintenance(session_factory, services):
        calls.append("notifications")

    monkeypatch.setattr(
        worker_module, "recover_orphaned_runs", fail_recovery
    )
    monkeypatch.setattr(
        worker_module,
        "run_notification_maintenance",
        fake_notification_maintenance,
    )

    with pytest.raises(RuntimeError, match="recovery failed"):
        await worker_module.run_maintenance(
            db_factory, make_services(FakeEmailSender())
        )

    assert calls == []
