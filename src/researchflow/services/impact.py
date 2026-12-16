import math
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.enums import DecisionSource, ScreeningStatus
from researchflow.models import PlanVersion, Watch, WatchPaper, utcnow
from researchflow.services.pilot import (
    ESTIMATED_USD_PER_CANDIDATE,
    PILOT_SCREENING_BATCH_SIZE,
    PILOT_SECONDS_PER_SCREENING_BATCH,
)

IMPACT_PREVIEW_TTL = timedelta(hours=24)
APPLY_MODES = ("FUTURE_ONLY", "RESCREEN_EXISTING", "REBUILD_BASELINE")
SCREENING_STATUSES = (
    ScreeningStatus.PENDING.value,
    ScreeningStatus.INCLUDED.value,
    ScreeningStatus.EXCLUDED.value,
    ScreeningStatus.BORDERLINE.value,
    ScreeningStatus.FAILED.value,
)


async def live_decision_counts(
    session: AsyncSession, watch_id: uuid.UUID
) -> dict[str, object]:
    total = await session.scalar(
        select(func.count())
        .select_from(WatchPaper)
        .where(WatchPaper.watch_id == watch_id)
    )
    human = await session.scalar(
        select(func.count())
        .select_from(WatchPaper)
        .where(
            WatchPaper.watch_id == watch_id,
            WatchPaper.decision_source == DecisionSource.HUMAN.value,
        )
    )
    status_rows = await session.execute(
        select(WatchPaper.inclusion_status, func.count())
        .where(WatchPaper.watch_id == watch_id)
        .group_by(WatchPaper.inclusion_status)
    )
    counts_by_status = {
        status: int(count) for status, count in status_rows
    }
    total = int(total or 0)
    human = int(human or 0)
    return {
        "total": total,
        "auto": total - human,
        "human": human,
        "status_counts": {
            status: counts_by_status.get(status, 0)
            for status in SCREENING_STATUSES
        },
    }


async def build_plan_impact_preview(
    session: AsyncSession,
    watch: Watch,
    plan: PlanVersion,
    *,
    batch_size: int = PILOT_SCREENING_BATCH_SIZE,
) -> dict:
    counts = await live_decision_counts(session, watch.id)
    eligible = int(counts["auto"])
    batch_size = max(1, batch_size)
    calls = math.ceil(eligible / batch_size)
    preview = {
        "preview_id": uuid.uuid4().hex,
        "plan_version_id": str(plan.id),
        "plan_version": plan.version,
        "generated_at": utcnow().isoformat(),
        "expires_at": (utcnow() + IMPACT_PREVIEW_TTL).isoformat(),
        "counts": {
            "total": counts["total"],
            "auto": counts["auto"],
            "human": counts["human"],
        },
        "status_counts": counts["status_counts"],
        "pilot_unique_candidates": int(
            (plan.pilot_json or {}).get("unique_candidates", 0) or 0
        ),
        "rescreen": {
            "eligible": eligible,
            "protected_human": int(counts["human"]),
            "estimated_screening_calls": calls,
            "estimated_screening_usd": round(
                eligible * ESTIMATED_USD_PER_CANDIDATE, 6
            ),
            "estimated_screening_minutes": math.ceil(
                calls * PILOT_SECONDS_PER_SCREENING_BATCH / 60
            ),
        },
        "apply_modes": list(APPLY_MODES),
    }
    plan.impact_preview_json = preview
    await session.commit()
    await session.refresh(plan)
    return preview


def parse_preview_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def preview_is_fresh(
    preview: dict, *, now: datetime | None = None
) -> bool:
    if not preview or not preview.get("preview_id"):
        return False
    expires_at = parse_preview_time(preview.get("expires_at"))
    if expires_at is None:
        return False
    return expires_at > (now or utcnow())
