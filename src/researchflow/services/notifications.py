import asyncio
import logging
import time
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from researchflow.enums import (
    JobStatus,
    NotificationKind,
    NotificationStatus,
)
from researchflow.models import (
    AppSettings,
    Digest,
    Job,
    Notification,
    Run,
    utcnow,
)
from researchflow.runtime import Services
from researchflow.services.app_settings import get_or_create_app_settings
from researchflow.services.budget import (
    acquire_budget_lock,
    budget_alert_threshold,
    build_budget_snapshot,
)
from researchflow.services.digests import (
    RUN_ALERT,
    RUN_SUMMARY,
    build_digest_content,
    compute_trigger_reasons,
    render_budget_alert_email,
    render_run_email,
    render_test_email,
)
from researchflow.services.mailer import (
    EmailSender,
    OutboundEmail,
    sanitize_delivery_error,
)
from researchflow.state import TERMINAL_RUN_STATUSES

logger = logging.getLogger(__name__)
SEND_EMAIL_KIND = "send_email"
SEND_EMAIL_MAX_ATTEMPTS = 5
TEST_EMAIL_COOLDOWN_SECONDS = 60
TERMINAL_NOTIFICATION_STATUSES = {
    NotificationStatus.SENT.value,
    NotificationStatus.SKIPPED.value,
    NotificationStatus.FAILED.value,
}


class NotificationError(Exception):
    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        details: dict | None = None,
    ) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.details = details or {}


def notification_message_id(notification_id: uuid.UUID) -> str:
    return f"<{notification_id}@researchflow.local>"


def _trigger_reasons(notification: Notification) -> list[str]:
    reasons = (notification.metadata_json or {}).get("trigger_reasons") or []
    return [str(reason) for reason in reasons]


def initial_delivery_skip_reason(
    email_sender: EmailSender,
    recipients: list[str],
) -> str | None:
    if not email_sender.configured:
        return "SMTP_NOT_CONFIGURED"
    if not recipients:
        return "NO_RECIPIENTS"
    return None


def delivery_skip_reason(
    notification: Notification,
    app_settings: AppSettings,
    email_sender: EmailSender,
    recipients: list[str],
) -> str | None:
    if notification.kind == NotificationKind.RUN_DIGEST.value:
        reasons = _trigger_reasons(notification)
        should_send = (
            RUN_SUMMARY in reasons and app_settings.digest_email_enabled
        ) or (
            RUN_ALERT in reasons and app_settings.failure_alerts_enabled
        )
        if not should_send:
            return "ALERTS_DISABLED"
    elif notification.kind == NotificationKind.BUDGET_ALERT.value:
        if (
            not app_settings.budget_alerts_enabled
            or not app_settings.monthly_budget_enabled
        ):
            return "ALERTS_DISABLED"
    else:
        return "ALERTS_DISABLED"
    if not recipients:
        return "NO_RECIPIENTS"
    if not email_sender.configured:
        return "SMTP_NOT_CONFIGURED"
    return None


async def create_run_notification(
    session: AsyncSession,
    *,
    digest: Digest,
    run: Run,
    content: dict,
    services: Services,
    app_settings: AppSettings,
) -> Notification | None:
    reasons = compute_trigger_reasons(
        run.status,
        run.warnings_json or [],
        app_settings,
    )
    if not reasons:
        return None
    rendered = render_run_email(content, reasons, services.settings)
    recipients = [
        str(value) for value in (app_settings.email_recipients_json or [])
    ]
    skip_reason = initial_delivery_skip_reason(
        services.email_sender, recipients
    )
    notification = Notification(
        kind=NotificationKind.RUN_DIGEST.value,
        status=(
            NotificationStatus.SKIPPED.value
            if skip_reason
            else NotificationStatus.PENDING.value
        ),
        event_key=f"run:{run.id}",
        watch_id=run.watch_id,
        run_id=run.id,
        digest_id=digest.id,
        recipients_json=recipients,
        subject=rendered.subject,
        body_text=rendered.body_text,
        body_html=rendered.body_html,
        attempts=0,
        last_error=None,
        skip_reason=skip_reason,
        metadata_json={"trigger_reasons": reasons},
    )
    session.add(notification)
    await session.flush()
    notification.metadata_json = {
        "trigger_reasons": reasons,
        "included": content["counts"]["included"],
        "borderline": content["counts"]["borderline"],
        "excluded": content["counts"]["excluded"],
        "message_id": notification_message_id(notification.id),
    }
    logger.info(
        "run notification created notification_id=%s kind=%s event_key=%s "
        "trigger_reasons=%s skip_reason=%s",
        notification.id,
        notification.kind,
        notification.event_key,
        ",".join(reasons),
        skip_reason,
    )
    if skip_reason is None:
        session.add(
            Job(
                kind=SEND_EMAIL_KIND,
                payload={"notification_id": str(notification.id)},
                max_attempts=SEND_EMAIL_MAX_ATTEMPTS,
            )
        )
    return notification


async def _load_notification_for_update(
    session: AsyncSession,
    notification_id: uuid.UUID,
) -> Notification | None:
    return await session.scalar(
        select(Notification)
        .where(Notification.id == notification_id)
        .with_for_update()
    )


async def _active_email_job_exists(
    session: AsyncSession,
    notification_id: uuid.UUID,
) -> bool:
    job = await session.scalar(
        select(Job.id)
        .where(
            Job.kind == SEND_EMAIL_KIND,
            Job.status.in_(
                [JobStatus.PENDING.value, JobStatus.RUNNING.value]
            ),
            Job.payload["notification_id"].astext == str(notification_id),
        )
        .limit(1)
    )
    return job is not None


async def send_notification(
    session: AsyncSession,
    job: Job,
    services: Services,
) -> None:
    notification_id = uuid.UUID(str(job.payload["notification_id"]))
    notification = await _load_notification_for_update(session, notification_id)
    if notification is None:
        raise RuntimeError("NOTIFICATION_NOT_FOUND")
    if notification.status in TERMINAL_NOTIFICATION_STATUSES:
        return
    app_settings = await get_or_create_app_settings(session)
    recipients = [
        str(value) for value in (app_settings.email_recipients_json or [])
    ]
    skip_reason = delivery_skip_reason(
        notification,
        app_settings,
        services.email_sender,
        recipients,
    )
    if skip_reason is not None:
        notification.status = NotificationStatus.SKIPPED.value
        notification.skip_reason = skip_reason
        notification.last_error = None
        await session.commit()
        logger.info(
            "email send skipped notification_id=%s recipients=%d reason=%s",
            notification.id,
            len(recipients),
            skip_reason,
        )
        return

    notification.status = NotificationStatus.SENDING.value
    notification.attempts += 1
    notification.last_error = None
    notification.skip_reason = None
    await session.commit()
    email = OutboundEmail(
        recipients=tuple(recipients),
        subject=notification.subject,
        body_text=notification.body_text,
        body_html=notification.body_html,
        message_id=notification_message_id(notification.id),
    )
    try:
        await asyncio.to_thread(services.email_sender.send, email)
    except Exception as exc:
        error = sanitize_delivery_error(exc)
        notification.status = (
            NotificationStatus.FAILED.value
            if job.attempts >= job.max_attempts
            else NotificationStatus.PENDING.value
        )
        notification.last_error = error
        notification.skip_reason = None
        try:
            await session.commit()
        except Exception:
            await session.rollback()
        logger.warning(
            "email send failure notification_id=%s recipients=%d category=%s",
            notification.id,
            len(recipients),
            error,
        )
        raise

    notification.status = NotificationStatus.SENT.value
    notification.sent_at = utcnow()
    notification.last_error = None
    notification.skip_reason = None
    await session.commit()
    logger.info(
        "email send success notification_id=%s recipients=%d",
        notification.id,
        len(recipients),
    )


async def retry_notification(
    session: AsyncSession,
    notification_id: uuid.UUID,
    services: Services,
) -> Notification:
    notification = await _load_notification_for_update(session, notification_id)
    if notification is None:
        raise NotificationError("NOTIFICATION_NOT_FOUND", "通知不存在。")
    if notification.status == NotificationStatus.SENT.value:
        raise NotificationError(
            "NOTIFICATION_ALREADY_SENT", "该通知已经发送。"
        )
    if notification.status in {
        NotificationStatus.PENDING.value,
        NotificationStatus.SENDING.value,
    }:
        raise NotificationError(
            "RETRY_ALREADY_QUEUED", "该通知已有待发送任务。"
        )
    if await _active_email_job_exists(session, notification.id):
        raise NotificationError(
            "RETRY_ALREADY_QUEUED", "该通知已有待发送任务。"
        )

    app_settings = await get_or_create_app_settings(session)
    recipients = [
        str(value) for value in (app_settings.email_recipients_json or [])
    ]
    skip_reason = delivery_skip_reason(
        notification,
        app_settings,
        services.email_sender,
        recipients,
    )
    if skip_reason is not None:
        notification.status = NotificationStatus.SKIPPED.value
        notification.skip_reason = skip_reason
        notification.last_error = None
        await session.commit()
        raise NotificationError(
            skip_reason,
            f"当前配置仍无法发送：{skip_reason}",
            details={"skip_reason": skip_reason},
        )

    notification.status = NotificationStatus.PENDING.value
    notification.last_error = None
    notification.skip_reason = None
    notification.sent_at = None
    session.add(
        Job(
            kind=SEND_EMAIL_KIND,
            payload={"notification_id": str(notification.id)},
            max_attempts=SEND_EMAIL_MAX_ATTEMPTS,
        )
    )
    await session.commit()
    return notification


async def send_test_email(
    session: AsyncSession,
    services: Services,
    *,
    now: datetime | None = None,
) -> None:
    app_settings = await get_or_create_app_settings(session, for_update=True)
    recipients = [
        str(value) for value in (app_settings.email_recipients_json or [])
    ]
    if not services.email_sender.configured:
        raise NotificationError(
            "SMTP_NOT_CONFIGURED", "SMTP 尚未配置完整。"
        )
    if not recipients:
        raise NotificationError(
            "NO_RECIPIENTS", "尚未配置收件人。"
        )
    current = now or utcnow()
    if (
        app_settings.last_test_email_at is not None
        and current - app_settings.last_test_email_at
        < timedelta(seconds=TEST_EMAIL_COOLDOWN_SECONDS)
    ):
        raise NotificationError(
            "TEST_EMAIL_TOO_SOON", "测试邮件发送过于频繁，请稍后再试。"
        )
    app_settings.last_test_email_at = current
    await session.commit()

    rendered = render_test_email(services.settings)
    email = OutboundEmail(
        recipients=tuple(recipients),
        subject=rendered.subject,
        body_text=rendered.body_text,
        body_html=rendered.body_html,
        message_id=f"<test-{uuid.uuid4()}@researchflow.local>",
    )
    try:
        await asyncio.to_thread(services.email_sender.send, email)
    except Exception as exc:
        error = sanitize_delivery_error(exc)
        logger.warning(
            "test email send failure recipients=%d category=%s",
            len(recipients),
            error,
        )
        raise NotificationError(
            "TEST_EMAIL_FAILED",
            f"测试邮件发送失败：{error}",
        ) from exc
    logger.info("test email send success recipients=%d", len(recipients))


DISCONNECTED_NOTIFICATION_GRACE = timedelta(minutes=5)


async def process_missing_digests(
    session: AsyncSession,
    services: Services,
    *,
    limit: int = 20,
) -> int:
    app_settings = await get_or_create_app_settings(session)
    cutoff = app_settings.notifications_started_at
    run_ids = list(
        await session.scalars(
            select(Run.id)
            .outerjoin(Digest, Digest.run_id == Run.id)
            .where(
                Run.status.in_(TERMINAL_RUN_STATUSES),
                Run.finished_at.is_not(None),
                Run.finished_at >= cutoff,
                Digest.id.is_(None),
            )
            .order_by(Run.finished_at, Run.id)
            .limit(limit)
        )
    )
    await session.commit()
    created = 0
    for run_id in run_ids:
        try:
            run = await session.get(Run, run_id)
            if run is None:
                await session.rollback()
                continue
            current_settings = await get_or_create_app_settings(session)
            digest_id = uuid.uuid4()
            started = time.perf_counter()
            content = await build_digest_content(
                session,
                run,
                services.settings,
                digest_id=digest_id,
            )
            digest = Digest(
                id=digest_id,
                watch_id=run.watch_id,
                run_id=run.id,
                dataset_version_id=run.dataset_version_id,
                content_json=content,
            )
            session.add(digest)
            await session.flush()
            duration_ms = int((time.perf_counter() - started) * 1000)
            notification = await create_run_notification(
                session,
                digest=digest,
                run=run,
                content=content,
                services=services,
                app_settings=current_settings,
            )
            await session.commit()
            created += 1
            logger.info(
                "digest created run_id=%s digest_id=%s notification_id=%s "
                "duration_ms=%d",
                run.id,
                digest.id,
                notification.id if notification is not None else None,
                duration_ms,
            )
        except IntegrityError:
            await session.rollback()
            logger.info("digest already created by another worker run_id=%s", run_id)
        except Exception:
            await session.rollback()
            logger.exception("digest generation failed run_id=%s", run_id)
    return created


async def ensure_budget_alerts(
    session: AsyncSession,
    services: Services,
    *,
    now: datetime | None = None,
) -> Notification | None:
    await acquire_budget_lock(session)
    app_settings = await get_or_create_app_settings(session)
    if (
        not app_settings.monthly_budget_enabled
        or not app_settings.budget_alerts_enabled
    ):
        await session.commit()
        return None
    snapshot = await build_budget_snapshot(session, services.settings, now=now)
    threshold = budget_alert_threshold(snapshot)
    if threshold is None:
        await session.commit()
        return None
    period = snapshot.period
    existing = set(
        await session.scalars(
            select(Notification.event_key).where(
                Notification.kind == NotificationKind.BUDGET_ALERT.value,
                Notification.event_key.in_(
                    [
                        f"budget:{period}:80",
                        f"budget:{period}:100",
                    ]
                ),
            )
        )
    )
    event_key = f"budget:{period}:{threshold}"
    if threshold == 80 and f"budget:{period}:100" in existing:
        await session.commit()
        return None
    if event_key in existing:
        await session.commit()
        return None

    budget = snapshot.as_dict()
    rendered = render_budget_alert_email(
        period, threshold, budget, services.settings
    )
    recipients = [
        str(value) for value in (app_settings.email_recipients_json or [])
    ]
    skip_reason = initial_delivery_skip_reason(
        services.email_sender, recipients
    )
    notification = Notification(
        kind=NotificationKind.BUDGET_ALERT.value,
        status=(
            NotificationStatus.SKIPPED.value
            if skip_reason
            else NotificationStatus.PENDING.value
        ),
        event_key=event_key,
        watch_id=None,
        run_id=None,
        digest_id=None,
        recipients_json=recipients,
        subject=rendered.subject,
        body_text=rendered.body_text,
        body_html=rendered.body_html,
        attempts=0,
        last_error=None,
        skip_reason=skip_reason,
        metadata_json={},
    )
    try:
        session.add(notification)
        await session.flush()
        notification.metadata_json = {
            "threshold": threshold,
            "period": period,
            "limit_usd": budget["limit_usd"],
            "spent_usd": budget["spent_usd"],
            "reserved_usd": budget["reserved_usd"],
            "committed_usd": budget["committed_usd"],
            "available_usd": budget["available_usd"],
            "message_id": notification_message_id(notification.id),
        }
        if skip_reason is None:
            session.add(
                Job(
                    kind=SEND_EMAIL_KIND,
                    payload={"notification_id": str(notification.id)},
                    max_attempts=SEND_EMAIL_MAX_ATTEMPTS,
                )
            )
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return None
    logger.info(
        "budget alert created notification_id=%s kind=%s event_key=%s "
        "period=%s threshold=%s committed_usd=%s",
        notification.id,
        notification.kind,
        notification.event_key,
        period,
        threshold,
        budget["committed_usd"],
    )
    return notification


async def cleanup_disconnected_notifications(
    session: AsyncSession,
    *,
    now: datetime | None = None,
) -> int:
    cutoff = (now or utcnow()) - DISCONNECTED_NOTIFICATION_GRACE
    notifications = list(
        await session.scalars(
            select(Notification).where(
                Notification.status.in_(
                    [
                        NotificationStatus.PENDING.value,
                        NotificationStatus.SENDING.value,
                    ]
                ),
                Notification.updated_at < cutoff,
            )
        )
    )
    cleaned = 0
    for notification in notifications:
        if await _active_email_job_exists(session, notification.id):
            continue
        notification.status = NotificationStatus.FAILED.value
        notification.last_error = "DELIVERY_INTERRUPTED"
        notification.skip_reason = None
        cleaned += 1
    await session.commit()
    if cleaned:
        logger.warning("marked disconnected notifications failed count=%s", cleaned)
    return cleaned


async def run_notification_maintenance(
    session_factory: async_sessionmaker[AsyncSession],
    services: Services,
    *,
    now: datetime | None = None,
    digest_limit: int = 20,
) -> None:
    async def execute(name, operation):
        try:
            async with session_factory() as session:
                await operation(session)
        except Exception:
            logger.exception("notification maintenance failed step=%s", name)

    await execute(
        "missing_digests",
        lambda session: process_missing_digests(
            session, services, limit=digest_limit
        ),
    )
    await execute(
        "budget_alerts",
        lambda session: ensure_budget_alerts(session, services, now=now),
    )
    await execute(
        "disconnected_notifications",
        lambda session: cleanup_disconnected_notifications(session, now=now),
    )
