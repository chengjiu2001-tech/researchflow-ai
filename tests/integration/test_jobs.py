import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import inspect, select

from researchflow.jobs import (
    claim_job,
    enqueue_job,
    fail_job,
    run_available_once,
    run_worker,
)
from researchflow.models import Job, utcnow


@pytest.mark.asyncio
async def test_job_can_be_claimed_only_once(db_factory):
    async with db_factory() as session:
        job = await enqueue_job(session, "noop", {"value": 1})

    async def claim():
        async with db_factory() as session:
            return await claim_job(session, lease_seconds=60, worker_id="test")

    first, second = await asyncio.gather(claim(), claim())
    claimed = [job for job in (first, second) if job is not None]
    assert len(claimed) == 1
    assert claimed[0].id == job.id
    assert claimed[0].status == "RUNNING"


@pytest.mark.asyncio
async def test_expired_lease_is_reclaimed(db_factory):
    async with db_factory() as session:
        job = await enqueue_job(session, "noop", {})
        job_id = job.id
        job.status = "RUNNING"
        job.lease_until = utcnow() - timedelta(seconds=1)
        await session.commit()

    async with db_factory() as session:
        claimed = await claim_job(session, lease_seconds=60, worker_id="test")
    assert claimed is not None
    assert claimed.id == job_id
    assert claimed.status == "RUNNING"


@pytest.mark.asyncio
async def test_expired_lease_after_max_attempts_fails_instead_of_retrying(db_factory):
    async with db_factory() as session:
        job = await enqueue_job(session, "noop", {})
        job_id = job.id
        job.status = "RUNNING"
        job.attempts = 1
        job.max_attempts = 1
        job.lease_until = utcnow() - timedelta(seconds=1)
        await session.commit()

    async with db_factory() as session:
        claimed = await claim_job(session, lease_seconds=60, worker_id="test")
        assert claimed is None
        job = await session.get(Job, job_id)
        assert job is not None
        assert job.status == "FAILED"
        assert job.last_error == "lease expired after max attempts"


@pytest.mark.asyncio
async def test_failed_job_is_retried_until_max_attempts(db_factory):
    async with db_factory() as session:
        job = await enqueue_job(session, "boom", {})
        claimed = await claim_job(session, lease_seconds=60, worker_id="test")
        assert claimed is not None
        await fail_job(session, claimed, "boom", max_attempts=1)
        await session.refresh(job)
        assert job.status == "FAILED"


@pytest.mark.asyncio
async def test_run_available_once_dispatches_handler(db_factory):
    seen: list[str] = []

    async def handler(session, job: Job) -> None:
        seen.append(job.kind)
        await session.execute(select(1))

    async with db_factory() as session:
        job = await enqueue_job(session, "noop", {})
        job_id = job.id

    ran = await run_available_once(db_factory, {"noop": handler}, worker_id="test")
    assert ran is True
    assert seen == ["noop"]

    async with db_factory() as session:
        job = await session.get(Job, job_id)
        assert job is not None
        assert job.status == "SUCCEEDED"
        assert job.lease_until is None


@pytest.mark.asyncio
async def test_handler_failure_requeues_job_after_session_rollback(db_factory):
    async def handler(session, job: Job) -> None:
        await session.execute(select(1))
        raise ValueError("boom")

    async with db_factory() as session:
        job = await enqueue_job(session, "boom", {})
        job_id = job.id

    ran = await run_available_once(db_factory, {"boom": handler}, worker_id="test")
    assert ran is True

    async with db_factory() as session:
        job = await session.get(Job, job_id)
        assert job is not None
        assert job.status == "PENDING"
        assert job.status != "RUNNING"
        assert job.attempts == 1
        assert job.lease_until is None
        assert job.last_error is not None
        assert "ValueError" in job.last_error
        assert "boom" in job.last_error


@pytest.mark.asyncio
async def test_handler_failure_at_max_attempts_marks_job_failed(db_factory):
    async def handler(session, job: Job) -> None:
        await session.execute(select(1))
        raise ValueError("boom")

    async with db_factory() as session:
        job = await enqueue_job(session, "boom", {})
        job.max_attempts = 1
        await session.commit()
        job_id = job.id

    ran = await run_available_once(db_factory, {"boom": handler}, worker_id="test")
    assert ran is True

    async with db_factory() as session:
        job = await session.get(Job, job_id)
        assert job is not None
        assert job.status == "FAILED"
        assert job.attempts == 1
        assert job.lease_until is None
        assert job.last_error is not None
        assert "ValueError" in job.last_error


@pytest.mark.asyncio
async def test_fail_job_after_rollback_updates_persisted_job(db_factory):
    async with db_factory() as session:
        job = await enqueue_job(session, "noop", {})
        job_id = job.id
        claimed = await claim_job(session, lease_seconds=60, worker_id="test")
        assert claimed is not None
        assert claimed.id == job_id

        await session.execute(select(1))
        await session.rollback()
        assert inspect(claimed).expired is True

        before = utcnow()
        await fail_job(session, claimed, "boom")

    async with db_factory() as session:
        job = await session.get(Job, job_id)
        assert job is not None
        assert job.status == "PENDING"
        assert job.attempts == 1
        assert job.lease_until is None
        assert job.last_error == "boom"
        assert job.available_at > before


@pytest.mark.asyncio
async def test_fail_job_retry_sets_future_available_at_and_truncates_error(db_factory):
    async with db_factory() as session:
        job = await enqueue_job(session, "noop", {})
        job_id = job.id
        claimed = await claim_job(session, lease_seconds=60, worker_id="test")
        assert claimed is not None
        before = utcnow()
        await fail_job(session, claimed, "x" * 5000)

    async with db_factory() as session:
        job = await session.get(Job, job_id)
        assert job is not None
        assert job.status == "PENDING"
        assert job.attempts == 1
        assert job.lease_until is None
        assert job.last_error == "x" * 4000
        assert job.available_at > before


@pytest.mark.asyncio
async def test_run_worker_calls_before_claim_each_iteration(db_factory):
    calls = 0

    async def before_claim() -> None:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise RuntimeError("stop worker")

    with pytest.raises(RuntimeError, match="stop worker"):
        await run_worker(db_factory, {}, idle_sleep=0, before_claim=before_claim)

    assert calls == 3


@pytest.mark.asyncio
async def test_claim_job_prefers_available_send_email_over_run_job(db_factory):
    now = utcnow()
    async with db_factory() as session:
        run_job = Job(
            kind="execute_baseline",
            payload={"run_id": "run"},
            available_at=now - timedelta(minutes=2),
            created_at=now - timedelta(minutes=3),
        )
        email_job = Job(
            kind="send_email",
            payload={"notification_id": "notification"},
            available_at=now,
            created_at=now,
        )
        session.add_all([run_job, email_job])
        await session.commit()
        email_job_id = email_job.id

    async with db_factory() as session:
        claimed = await claim_job(session, worker_id="test")

    assert claimed is not None
    assert claimed.id == email_job_id
    assert claimed.kind == "send_email"


@pytest.mark.asyncio
async def test_claim_job_does_not_preempt_send_email_backoff(db_factory):
    now = utcnow()
    async with db_factory() as session:
        run_job = Job(
            kind="execute_baseline",
            payload={"run_id": "run"},
            available_at=now - timedelta(minutes=2),
            created_at=now - timedelta(minutes=3),
        )
        email_job = Job(
            kind="send_email",
            payload={"notification_id": "notification"},
            available_at=now + timedelta(minutes=5),
            created_at=now - timedelta(minutes=4),
        )
        session.add_all([run_job, email_job])
        await session.commit()
        run_job_id = run_job.id

    async with db_factory() as session:
        claimed = await claim_job(session, worker_id="test")

    assert claimed is not None
    assert claimed.id == run_job_id
    assert claimed.kind == "execute_baseline"
