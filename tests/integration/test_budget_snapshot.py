from datetime import timedelta
from decimal import Decimal

from researchflow.config import Settings
from researchflow.enums import JobStatus, RunStatus
from researchflow.models import (
    Job,
    ModelCall,
    PlanVersion,
    Run,
    Watch,
    utcnow,
)
from researchflow.services.app_settings import get_or_create_app_settings
from researchflow.services.budget import build_budget_snapshot


async def test_snapshot_uses_spent_plus_active_run_reserve_plus_plan_reserve(
    db_session,
):
    now = utcnow()
    watch = Watch(name="Budget", question="q", sources=[])
    db_session.add(watch)
    await db_session.flush()
    plan = PlanVersion(
        watch_id=watch.id,
        version=1,
        status="ACTIVE",
        plan_json={},
    )
    db_session.add(plan)
    await db_session.flush()
    active_run = Run(
        watch_id=watch.id,
        mode="DELTA",
        status=RunStatus.SCREENING.value,
        plan_version_id=plan.id,
        budget_limit_usd=Decimal("3.00"),
        actual_cost_usd=Decimal("1.00"),
    )
    terminal_run = Run(
        watch_id=watch.id,
        mode="BASELINE",
        status=RunStatus.COMPLETED.value,
        plan_version_id=plan.id,
        budget_limit_usd=Decimal("5.00"),
        actual_cost_usd=Decimal("0"),
    )
    db_session.add_all([active_run, terminal_run])
    await db_session.flush()
    db_session.add_all(
        [
            ModelCall(
                watch_id=watch.id,
                run_id=active_run.id,
                stage="SCREENING",
                agent="screener",
                model="deepseek-flash",
                provider_model="deepseek-flash",
                cost_usd=Decimal("2.50"),
                prompt_version="screen.v1",
                input_hash="current",
                created_at=now,
            ),
            ModelCall(
                watch_id=watch.id,
                stage="SCREENING",
                agent="screener",
                model="deepseek-flash",
                provider_model="deepseek-flash",
                cost_usd=Decimal("9.00"),
                prompt_version="screen.v1",
                input_hash="old",
                created_at=now - timedelta(days=40),
            ),
            Job(
                kind="generate_plan",
                payload={},
                status=JobStatus.PENDING.value,
            ),
            Job(
                kind="generate_plan",
                payload={},
                status=JobStatus.RUNNING.value,
            ),
            Job(
                kind="generate_plan",
                payload={},
                status=JobStatus.SUCCEEDED.value,
            ),
        ]
    )
    app_settings = await get_or_create_app_settings(db_session)
    app_settings.monthly_budget_usd = Decimal("10.00")
    await db_session.commit()

    config = Settings(
        _env_file=None,
        plan_generation_reserve_usd=Decimal("1.00"),
    )
    snapshot = await build_budget_snapshot(db_session, config, now=now)

    assert snapshot.enabled is True
    assert snapshot.spent_usd == Decimal("2.50")
    assert snapshot.reserved_run_usd == Decimal("2.00")
    assert snapshot.reserved_plan_usd == Decimal("2.00")
    assert snapshot.reserved_usd == Decimal("4.00")
    assert snapshot.committed_usd == Decimal("6.50")
    assert snapshot.available_usd == Decimal("3.50")
    assert snapshot.as_dict()["spent_usd"] == "2.50"

    app_settings.monthly_budget_enabled = False
    await db_session.commit()
    disabled = await build_budget_snapshot(db_session, config, now=now)
    assert disabled.enabled is False
    assert disabled.committed_usd == Decimal("6.50")
