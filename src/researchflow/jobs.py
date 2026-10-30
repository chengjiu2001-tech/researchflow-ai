import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from sqlalchemy import case, inspect, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from researchflow.enums import JobStatus
from researchflow.models import Job, utcnow

Handler = Callable[[AsyncSession, Job], Awaitable[None]]
BeforeClaim = Callable[[], Awaitable[None]]


async def enqueue_job(
    session: AsyncSession,
    kind: str,
    payload: dict,
    *,
    available_at: datetime | None = None,
) -> Job:
    job = Job(kind=kind, payload=payload, available_at=available_at or utcnow())
    session.add(job)
    await session.commit()
    await session.refresh(job)
    return job


async def claim_job(
    session: AsyncSession,
    *,
    lease_seconds: int = 120,
    worker_id: str = "worker-1",
) -> Job | None:
    now = utcnow()
    await session.execute(
        update(Job)
        .where(
            Job.status == JobStatus.RUNNING.value,
            Job.lease_until.is_not(None),
            Job.lease_until < now,
            Job.attempts >= Job.max_attempts,
        )
        .values(
            status=JobStatus.FAILED.value,
            lease_until=None,
            last_error="lease expired after max attempts",
        )
    )
    await session.execute(
        update(Job)
        .where(
            Job.status == JobStatus.RUNNING.value,
            Job.lease_until.is_not(None),
            Job.lease_until < now,
            Job.attempts < Job.max_attempts,
        )
        .values(status=JobStatus.PENDING.value, lease_until=None, available_at=now)
    )
    await session.commit()
    statement = (
        select(Job)
        .where(Job.status == JobStatus.PENDING.value, Job.available_at <= now)
        .order_by(
            case((Job.kind == "send_email", 0), else_=1),
            Job.available_at,
            Job.created_at,
        )
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    job = (await session.execute(statement)).scalar_one_or_none()
    if job is None:
        await session.rollback()
        return None
    job.status = JobStatus.RUNNING.value
    job.attempts += 1
    job.lease_until = now + timedelta(seconds=lease_seconds)
    job.last_error = None
    await session.commit()
    await session.refresh(job)
    return job


async def complete_job(session: AsyncSession, job: Job) -> None:
    identity = inspect(job).identity
    if identity is None:
        return
    current = await session.get(Job, identity[0])
    if current is None:
        return
    current.status = JobStatus.SUCCEEDED.value
    current.lease_until = None
    await session.commit()


async def fail_job(
    session: AsyncSession,
    job: Job,
    error: str,
    *,
    max_attempts: int | None = None,
) -> None:
    identity = inspect(job).identity
    if identity is None:
        return
    current = await session.get(Job, identity[0])
    if current is None:
        return
    limit = max_attempts if max_attempts is not None else current.max_attempts
    current.last_error = error[:4000]
    current.lease_until = None
    if current.attempts >= limit:
        current.status = JobStatus.FAILED.value
    else:
        current.status = JobStatus.PENDING.value
        delay = min(2**current.attempts, 60)
        current.available_at = utcnow() + timedelta(seconds=delay)
    await session.commit()


async def run_available_once(
    session_factory: async_sessionmaker[AsyncSession],
    handlers: dict[str, Handler],
    *,
    worker_id: str = "worker-1",
) -> bool:
    async with session_factory() as session:
        job = await claim_job(session, lease_seconds=120, worker_id=worker_id)
        if job is None:
            return False
        handler = handlers.get(job.kind)
        if handler is None:
            await fail_job(session, job, f"unknown job kind: {job.kind}", max_attempts=0)
            return True
        try:
            await handler(session, job)
        except Exception as exc:
            await session.rollback()
            await fail_job(session, job, f"{type(exc).__name__}: {exc}")
        else:
            await complete_job(session, job)
        return True


async def run_worker(
    session_factory: async_sessionmaker[AsyncSession],
    handlers: dict[str, Handler],
    *,
    worker_id: str = "worker-1",
    idle_sleep: float = 1.0,
    before_claim: BeforeClaim | None = None,
) -> None:
    while True:
        if before_claim is not None:
            # Recovery failures propagate: do not leave an orphaned Run
            # silently wedged while the worker keeps claiming jobs.
            await before_claim()
        ran = await run_available_once(session_factory, handlers, worker_id=worker_id)
        if not ran:
            await asyncio.sleep(idle_sleep)
