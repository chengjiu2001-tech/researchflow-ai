import asyncio
from datetime import timedelta

import pytest

from researchflow.jobs import claim_job, enqueue_job, fail_job, run_available_once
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

    async with db_factory() as session:
        await enqueue_job(session, "noop", {})

    ran = await run_available_once(db_factory, {"noop": handler}, worker_id="test")
    assert ran is True
    assert seen == ["noop"]
