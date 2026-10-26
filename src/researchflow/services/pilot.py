import math
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.connectors.base import AcademicConnector, ConnectorError, SearchSpec
from researchflow.enums import WatchStatus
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
    # Defense in depth: a job queued before the watch was archived must not
    # call an external source or mutate the plan.
    if watch.status == WatchStatus.ARCHIVED.value:
        raise PilotError("WATCH_ARCHIVED")
    validation = plan.validation_json or {}
    if not validation.get("valid"):
        raise PilotError("PLAN_NOT_VALIDATED")

    draft = PlanDraft.model_validate(plan.plan_json)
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

        any_success = any_success or bool(page.papers)
        source_count = 0
        for paper in page.papers:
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
    plan.pilot_json = {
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
    if any_success and watch.status == WatchStatus.DRAFT.value:
        watch.status = WatchStatus.PILOT_READY.value
    await session.commit()
    await session.refresh(plan)
    return plan
