import math
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.connectors.base import AcademicConnector, ConnectorError, SearchSpec
from researchflow.enums import PlanStatus, WatchStatus
from researchflow.models import PlanVersion, Watch
from researchflow.services.compiler import PlanDraft
from researchflow.services.identity import normalize_doi, parse_arxiv_id

# 规划用的保守估算，不是报价：按 flash 峰时价格、每篇约 1.2k 输入 + 120 输出
# token、每批 10 篇、每批约 60 秒调用耗时折算。
ESTIMATED_USD_PER_CANDIDATE = 0.0005
PILOT_SCREENING_BATCH_SIZE = 10
PILOT_SECONDS_PER_SCREENING_BATCH = 60
MAX_PILOT_SAMPLES = 20
PILOT_PAGE_SIZE = 25


class PilotError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def _latest_plan_version(
    session: AsyncSession, watch_id: uuid.UUID
) -> int | None:
    return await session.scalar(
        select(func.max(PlanVersion.version)).where(PlanVersion.watch_id == watch_id)
    )


async def validate_pilot_request(
    session: AsyncSession, plan: PlanVersion, watch: Watch
) -> None:
    """Reject a pilot that must not run; shared by the API and the worker."""
    if watch.status == WatchStatus.ARCHIVED.value:
        raise PilotError("WATCH_ARCHIVED")
    latest = await _latest_plan_version(session, plan.watch_id)
    if latest is not None and plan.version != latest:
        raise PilotError("PLAN_VERSION_STALE")
    if plan.status != PlanStatus.VALIDATED.value:
        raise PilotError("PLAN_NOT_VALIDATED")
    if not (plan.validation_json or {}).get("valid"):
        raise PilotError("PLAN_NOT_VALIDATED")


def _reject_duplicate_source_queries(draft: PlanDraft) -> None:
    # The compiler enforces one query per source, but a stored plan may
    # predate that rule or bypass it. Never silently drop one of the queries.
    sources = [query.source for query in draft.source_queries]
    if len(sources) != len(set(sources)):
        raise PilotError("PLAN_INVALID")


async def run_pilot(
    session: AsyncSession,
    plan_id: uuid.UUID,
    connectors: dict[str, AcademicConnector],
) -> PlanVersion:
    plan = await session.get(PlanVersion, plan_id)
    if plan is None:
        raise PilotError("PLAN_NOT_FOUND")
    watch = await session.get(Watch, plan.watch_id)
    if watch is None:
        raise PilotError("WATCH_NOT_FOUND")
    await validate_pilot_request(session, plan, watch)

    # A successful pilot is terminal for this plan version. A repeated worker
    # invocation must not replace its approved evidence with a later result.
    if (plan.pilot_json or {}).get("success"):
        return plan

    draft = PlanDraft.model_validate(plan.plan_json)
    _reject_duplicate_source_queries(draft)
    watch_id = watch.id
    # Release the read transaction before going to the network. No writes have
    # happened yet; the final transaction below re-locks and re-checks state.
    await session.commit()

    per_source: dict[str, dict] = {}
    samples: list[dict] = []
    seen: set[str] = set()
    any_success = False

    for query in draft.source_queries:
        source = query.source
        connector = connectors.get(source)
        if connector is None:
            per_source[source] = {"status": "SKIPPED", "reason": "connector not configured"}
            continue
        try:
            page = await connector.search(
                SearchSpec(
                    query=query.query,
                    date_from=draft.time_range.from_,
                    date_to=draft.time_range.to,
                    page_size=PILOT_PAGE_SIZE,
                )
            )
        except ConnectorError as exc:
            per_source[source] = {"status": "FAILED", "error": str(exc)}
            continue
        except Exception as exc:
            per_source[source] = {"status": "FAILED", "error": f"{type(exc).__name__}: {exc}"}
            continue

        # One first page per source, even if a connector ignores page_size.
        page_papers = page.papers[:PILOT_PAGE_SIZE]
        any_success = any_success or bool(page_papers)
        source_count = 0
        for paper in page_papers:
            doi = normalize_doi(paper.doi)
            arxiv = parse_arxiv_id(paper.arxiv_id)
            if doi:
                key = f"doi:{doi}"
            elif arxiv:
                key = f"arxiv:{arxiv.base}"
            else:
                key = f"{paper.source}:{paper.source_record_id}"
            if key in seen:
                continue
            seen.add(key)
            source_count += 1
            if len(samples) < MAX_PILOT_SAMPLES:
                samples.append(
                    {
                        "source": paper.source,
                        "title": paper.title,
                        "publication_date": paper.publication_date.isoformat()
                        if paper.publication_date
                        else None,
                    }
                )
        per_source[source] = {"status": "SUCCEEDED", "records": source_count}

    screening_calls = math.ceil(len(seen) / PILOT_SCREENING_BATCH_SIZE)
    pilot_json = {
        "success": any_success,
        "sources": per_source,
        "samples": samples,
        "unique_candidates": len(seen),
        "estimated_screening_calls": screening_calls,
        "estimated_screening_usd": round(len(seen) * ESTIMATED_USD_PER_CANDIDATE, 6),
        "estimated_screening_minutes": math.ceil(
            screening_calls * PILOT_SECONDS_PER_SCREENING_BATCH / 60
        ),
    }

    # Short final transaction: lock the watch first, then the plan, and
    # re-check everything that could have changed while the network calls ran.
    locked_watch = await session.scalar(
        select(Watch)
        .where(Watch.id == watch_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if locked_watch is None:
        await session.rollback()
        raise PilotError("WATCH_NOT_FOUND")
    locked_plan = await session.scalar(
        select(PlanVersion)
        .where(PlanVersion.id == plan_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_plan is None or locked_plan.watch_id != locked_watch.id:
        await session.rollback()
        raise PilotError("PLAN_NOT_FOUND")
    try:
        await validate_pilot_request(session, locked_plan, locked_watch)
    except PilotError:
        await session.rollback()
        raise
    if (locked_plan.pilot_json or {}).get("success"):
        # Another session committed a successful pilot while this run was in
        # flight. The final transaction wrote nothing, so commit to release the
        # locks and keep the returned instance usable; rolling back here would
        # expire its attributes and trip MissingGreenlet on the next read.
        await session.commit()
        return locked_plan

    locked_plan.pilot_json = pilot_json
    if any_success and locked_watch.status == WatchStatus.DRAFT.value:
        locked_watch.status = WatchStatus.PILOT_READY.value
    await session.commit()
    await session.refresh(locked_plan)
    return locked_plan
