import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.config import Settings
from researchflow.enums import DecisionSource, RunStatus, ScreeningStatus
from researchflow.models import (
    Paper,
    PaperIdentifier,
    Run,
    RunPaper,
    RunSource,
    ScreeningDecision,
    Watch,
    WatchPaper,
)
from researchflow.services.budget import BudgetSnapshot, build_budget_snapshot

RUN_SUMMARY = "RUN_SUMMARY"
RUN_ALERT = "RUN_ALERT"

ALERT_WARNING_CODES = frozenset(
    {
        "SOURCE_SEARCH_FAILED",
        "SOURCE_NOT_CONFIGURED",
        "SOURCE_SKIPPED",
        "PAGINATION_LIMIT_REACHED",
        "SCREENING_BATCH_FAILED",
        "BUDGET_LIMITED",
        "RUN_FAILED",
    }
)
NON_ALERT_WARNING_CODES = frozenset(
    {
        "BORDERLINE_DEFERRED",
        "EXTRACTION_DEFERRED",
        "NO_INCLUDED_PAPERS",
        "NO_NEW_INCLUDED_PAPERS",
        "CANDIDATE_CAP_REACHED",
        "DUPLICATE_QUERY",
        "PLAN_WINDOW_COVERED",
        "DELTA_WINDOW_EMPTY",
        "DELTA_NO_NEW_PAPERS",
        "IDENTITY_CONFLICT",
        "SCREENING_COMPLETE",
        "BACKFILL_SCREENING",
    }
)
ACTIONABLE_STATUSES = {
    ScreeningStatus.INCLUDED.value,
    ScreeningStatus.BORDERLINE.value,
}
TERMINAL_NOTIFY_STATUSES = {
    RunStatus.COMPLETED.value,
    RunStatus.COMPLETED_WITH_WARNINGS.value,
    RunStatus.FAILED.value,
}
SHANGHAI = ZoneInfo("Asia/Shanghai")
TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "templates"
EMAIL_ENV = Environment(
    loader=FileSystemLoader(TEMPLATE_DIR),
    autoescape=select_autoescape(enabled_extensions=("html", "htm")),
    trim_blocks=True,
    lstrip_blocks=True,
)
RUN_STATUS_LABELS = {
    "QUEUED": "排队中",
    "RUNNING": "运行中",
    "COMPLETED": "完成",
    "COMPLETED_WITH_WARNINGS": "完成（有警告）",
    "FAILED": "失败",
    "CANCELLED": "已取消",
}
RUN_MODE_LABELS = {
    "BASELINE": "基线",
    "DELTA": "增量",
    "BACKFILL": "重筛",
}
TRIGGER_LABELS = {
    "SCHEDULE": "自动检查",
    "MANUAL": "手动检查",
}
SCREENING_STATUS_LABELS = {
    "INCLUDED": "纳入",
    "BORDERLINE": "待审核",
    "EXCLUDED": "排除",
    "PENDING": "待筛选",
    "FAILED": "筛选失败",
}
SOURCE_STATUS_LABELS = {
    "PENDING": "待处理",
    "RUNNING": "进行中",
    "SUCCEEDED": "成功",
    "PARTIAL": "部分完成",
    "FAILED": "失败",
    "SKIPPED": "跳过",
}
WARNING_SUMMARIES = {
    "SOURCE_SEARCH_FAILED": "来源检索失败；该来源本次覆盖可能不完整。",
    "SOURCE_NOT_CONFIGURED": "来源未配置连接器，未执行检索。",
    "SOURCE_SKIPPED": "来源本次被跳过。",
    "PAGINATION_LIMIT_REACHED": "来源翻页达到上限，覆盖可能不完整。",
    "SCREENING_BATCH_FAILED": "有筛选批次失败，部分论文可能未得到结论。",
    "BUDGET_LIMITED": "单次运行达到预算上限，后续筛选未执行。",
    "RUN_FAILED": "运行失败。",
    "BORDERLINE_DEFERRED": "部分待审核论文已延后。",
    "EXTRACTION_DEFERRED": "字段抽取已延后。",
    "NO_INCLUDED_PAPERS": "本次没有纳入论文。",
    "NO_NEW_INCLUDED_PAPERS": "本次没有新增纳入论文。",
    "CANDIDATE_CAP_REACHED": "候选数量达到本次上限。",
    "DUPLICATE_QUERY": "计划中存在重复查询，已合并。",
    "PLAN_WINDOW_COVERED": "计划时间范围已全部覆盖。",
    "DELTA_WINDOW_EMPTY": "本次增量窗口为空。",
    "DELTA_NO_NEW_PAPERS": "本次增量没有新论文。",
    "IDENTITY_CONFLICT": "论文身份存在冲突，已保守合并。",
    "SCREENING_COMPLETE": "筛选已完成。",
    "BACKFILL_SCREENING": "本次为重筛运行，结果不保证是首次发现。",
}
SOURCE_GAP_SUMMARIES = {
    "CONNECTOR_NOT_CONFIGURED": "来源连接器未配置。",
    "CANDIDATE_CAP_REACHED": "候选配额已用尽。",
    "PAGINATION_LIMIT_REACHED": "翻页达到上限，覆盖可能不完整。",
    "DELTA_WINDOW_EMPTY": "增量窗口为空。",
    "PLAN_WINDOW_COVERED": "计划时间范围已全部覆盖。",
}
RUN_EMAIL_PAPER_LIMIT = 20
SOURCE_STATUS_NOTES = {
    "PARTIAL": "部分完成；原始错误仅见站内 digest。",
    "FAILED": "检索失败；原始错误仅见站内 digest。",
}


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    body_text: str
    body_html: str


def _warning_code(warning: dict) -> str | None:
    code = warning.get("code")
    return str(code) if code else None


def run_has_alert(run_status: str, warnings: list[dict] | None) -> bool:
    if run_status == RunStatus.FAILED.value:
        return True
    return any(
        _warning_code(warning) in ALERT_WARNING_CODES
        for warning in (warnings or [])
        if isinstance(warning, dict)
    )


def compute_trigger_reasons(
    run_status: str,
    warnings: list[dict] | None,
    app_settings: Any,
) -> list[str]:
    if run_status not in TERMINAL_NOTIFY_STATUSES:
        return []
    reasons: list[str] = []
    if app_settings.digest_email_enabled:
        reasons.append(RUN_SUMMARY)
    if app_settings.failure_alerts_enabled and run_has_alert(run_status, warnings):
        reasons.append(RUN_ALERT)
    return reasons


def effective_status(
    run_paper: RunPaper,
    watch_paper: WatchPaper | None,
) -> str:
    if (
        watch_paper is not None
        and watch_paper.decision_source == DecisionSource.HUMAN.value
    ):
        return watch_paper.inclusion_status
    return run_paper.screening_status


def actionable_content(
    rows: list[tuple[RunPaper, Paper, WatchPaper | None]],
    decisions_by_watch_paper: dict[uuid.UUID, ScreeningDecision],
    identifiers_by_paper: dict[uuid.UUID, dict[str, str]],
) -> tuple[dict, list[dict]]:
    counts = {
        "candidates": len(rows),
        "included": 0,
        "borderline": 0,
        "excluded": 0,
        "failed": 0,
        "pending": 0,
    }
    actionable: list[dict] = []
    for run_paper, paper, watch_paper in rows:
        status = effective_status(run_paper, watch_paper)
        if status == ScreeningStatus.INCLUDED.value:
            counts["included"] += 1
        elif status == ScreeningStatus.BORDERLINE.value:
            counts["borderline"] += 1
        elif status == ScreeningStatus.EXCLUDED.value:
            counts["excluded"] += 1
        if run_paper.screening_status == ScreeningStatus.PENDING.value:
            counts["pending"] += 1
        elif run_paper.screening_status == ScreeningStatus.FAILED.value:
            counts["failed"] += 1
        if status not in ACTIONABLE_STATUSES:
            continue
        decision = (
            decisions_by_watch_paper.get(watch_paper.id)
            if watch_paper is not None
            else None
        )
        identifiers = identifiers_by_paper.get(paper.id, {})
        actionable.append(
            {
                "paper_id": str(paper.id),
                "watch_paper_id": str(watch_paper.id) if watch_paper else None,
                "title": paper.title,
                "authors": list(paper.authors or []),
                "publication_date": (
                    paper.publication_date.isoformat()
                    if paper.publication_date
                    else None
                ),
                "venue": paper.venue,
                "doi": identifiers.get("doi"),
                "arxiv_id": identifiers.get("arxiv"),
                "url": paper.url,
                "effective_status": status,
                "rationale": decision.rationale if decision else "",
                "confidence_band": decision.confidence_band if decision else "",
            }
        )
    actionable.sort(
        key=lambda paper: (
            0 if paper["effective_status"] == ScreeningStatus.INCLUDED.value else 1,
            str(paper["title"]).casefold(),
        )
    )
    return counts, actionable


def _fixed_money(value: Any, places: int) -> str:
    amount = value if isinstance(value, Decimal) else Decimal(str(value or 0))
    return f"{amount:.{places}f}"


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


async def build_digest_content(
    session: AsyncSession,
    run: Run,
    config: Settings,
    *,
    digest_id: uuid.UUID,
    now: datetime | None = None,
) -> dict:
    watch = await session.get(Watch, run.watch_id)
    if watch is None:
        raise RuntimeError("WATCH_NOT_FOUND")

    statement = (
        select(RunPaper, Paper, WatchPaper)
        .join(Paper, Paper.id == RunPaper.paper_id)
        .outerjoin(
            WatchPaper,
            and_(
                WatchPaper.watch_id == run.watch_id,
                WatchPaper.paper_id == Paper.id,
            ),
        )
        .where(RunPaper.run_id == run.id)
    )
    rows = list((await session.execute(statement)).all())

    decisions: dict[uuid.UUID, ScreeningDecision] = {}
    decision_rows = await session.scalars(
        select(ScreeningDecision)
        .where(ScreeningDecision.run_id == run.id)
        .order_by(ScreeningDecision.created_at, ScreeningDecision.id)
    )
    for decision in decision_rows:
        decisions[decision.watch_paper_id] = decision

    identifiers: dict[uuid.UUID, dict[str, str]] = {}
    paper_ids = {paper.id for _, paper, _ in rows}
    if paper_ids:
        identifier_rows = await session.scalars(
            select(PaperIdentifier)
            .where(PaperIdentifier.paper_id.in_(paper_ids))
            .order_by(PaperIdentifier.is_primary.desc(), PaperIdentifier.id)
        )
        for identifier in identifier_rows:
            identifiers.setdefault(identifier.paper_id, {}).setdefault(
                identifier.namespace, identifier.identifier
            )

    sources = list(
        await session.scalars(
            select(RunSource)
            .where(RunSource.run_id == run.id)
            .order_by(RunSource.source)
        )
    )
    counts, actionable = actionable_content(rows, decisions, identifiers)
    counts["known_skipped"] = sum(
        int(source.records_known or 0) for source in sources
    )
    snapshot: BudgetSnapshot = await build_budget_snapshot(
        session, config, now=now
    )
    warnings = [
        warning for warning in (run.warnings_json or []) if isinstance(warning, dict)
    ]
    links = {
        "watch": f"/watches/{watch.id}",
        "run": f"/runs/{run.id}",
        "review": f"/watches/{watch.id}/review",
        "papers": f"/watches/{watch.id}/papers",
        "dataset": (
            f"/datasets/{run.dataset_version_id}"
            if run.dataset_version_id is not None
            else None
        ),
        "settings": "/settings",
        "digest": f"/digests/{digest_id}",
    }
    return {
        "version": 1,
        "watch": {
            "id": str(watch.id),
            "name": watch.name,
            "question": watch.question,
        },
        "run": {
            "id": str(run.id),
            "mode": run.mode,
            "trigger_type": run.trigger_type,
            "status": run.status,
            "started_at": _iso(run.started_at),
            "finished_at": _iso(run.finished_at),
            "actual_cost_usd": _fixed_money(run.actual_cost_usd, 6),
            "budget_limit_usd": _fixed_money(run.budget_limit_usd, 4),
            "warnings": warnings,
        },
        "counts": counts,
        "actionable_papers": actionable,
        "sources": [
            {
                "source": source.source,
                "status": source.status,
                "records_seen": source.records_seen,
                "records_new": source.records_new,
                "records_known": source.records_known,
                "coverage_gap": source.coverage_gap_json or {},
            }
            for source in sources
        ],
        "budget": snapshot.as_dict(),
        "links": links,
    }


def sanitize_subject(value: str, limit: int = 200) -> str:
    cleaned = " ".join(str(value or "").replace("\r", " ").replace("\n", " ").split())
    return cleaned[:limit]


def run_digest_subject(
    watch_name: str,
    run_status: str,
    trigger_reasons: list[str],
    included: int,
    borderline: int,
    excluded: int,
) -> str:
    name = sanitize_subject(watch_name, limit=80)
    if run_status == RunStatus.FAILED.value:
        subject = f"[ResearchFlow] {name}：运行失败"
    elif RUN_ALERT in trigger_reasons:
        subject = (
            f"[ResearchFlow] {name}：检查需注意"
            f"（{included} 纳入、{borderline} 待审核、{excluded} 排除）"
        )
    else:
        subject = (
            f"[ResearchFlow] {name}："
            f"{included} 纳入、{borderline} 待审核、{excluded} 排除"
        )
    return sanitize_subject(subject)


def budget_alert_subject(period: str, threshold: int) -> str:
    if threshold == 80:
        return sanitize_subject(f"[ResearchFlow] 月度预算已使用 80%（{period}）")
    if threshold == 100:
        return sanitize_subject(
            f"[ResearchFlow] 月度预算已达上限，新付费工作已暂停（{period}）"
        )
    raise ValueError(f"unsupported budget threshold: {threshold}")


def display_time(value: str | None) -> str:
    if not value:
        return "—"
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M")


def absolute_links(links: dict, base_url: str) -> dict:
    base = base_url.rstrip("/")
    return {
        key: f"{base}{value}" if value else None
        for key, value in links.items()
    }


def warning_summaries(warnings: list[dict]) -> list[dict]:
    result: list[dict] = []
    for warning in warnings:
        if not isinstance(warning, dict):
            continue
        code = str(warning.get("code") or "UNKNOWN")
        result.append(
            {"code": code, "summary": WARNING_SUMMARIES.get(code, code)}
        )
    return result


def source_gap_summary(source: dict) -> str:
    coverage_gap = source.get("coverage_gap") or {}
    reason = coverage_gap.get("reason")
    parts: list[str] = []
    if reason in SOURCE_GAP_SUMMARIES:
        parts.append(SOURCE_GAP_SUMMARIES[reason])
    status_note = SOURCE_STATUS_NOTES.get(str(source.get("status") or ""))
    if status_note:
        parts.append(status_note)
    return " ".join(parts) if parts else "—"


def _safe_http_url(value: str | None) -> str | None:
    if not value:
        return None
    candidate = str(value).strip()
    parsed = urlparse(candidate)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return candidate
    return None


def _paper_context(paper: dict) -> dict:
    url = _safe_http_url(paper.get("url"))
    authors = list(paper.get("authors") or [])
    displayed_authors = "、".join(authors[:5])
    if len(authors) > 5:
        displayed_authors += " 等"
    doi = paper.get("doi")
    arxiv_id = paper.get("arxiv_id")
    status = paper.get("effective_status")
    return {
        "title": paper.get("title") or "",
        "authors_text": displayed_authors or "—",
        "publication_date": paper.get("publication_date"),
        "venue": paper.get("venue"),
        "status_label": SCREENING_STATUS_LABELS.get(status, status or "—"),
        "link": url,
        "url_text": paper.get("url") if paper.get("url") and url is None else None,
        "doi": doi,
        "doi_url": f"https://doi.org/{quote(str(doi))}" if doi else None,
        "arxiv_id": arxiv_id,
        "arxiv_url": (
            f"https://arxiv.org/abs/{quote(str(arxiv_id))}" if arxiv_id else None
        ),
        "rationale": paper.get("rationale") or "",
        "confidence_band": paper.get("confidence_band") or "",
    }


def _run_email_context(
    content: dict,
    trigger_reasons: list[str],
    config: Settings,
) -> dict:
    run = content["run"]
    watch = content["watch"]
    counts = content["counts"]
    papers = [
        _paper_context(paper)
        for paper in content["actionable_papers"][:RUN_EMAIL_PAPER_LIMIT]
    ]
    warnings = warning_summaries(run.get("warnings") or [])
    sources = [
        {
            "source": source.get("source") or "",
            "status": source.get("status") or "",
            "status_label": SOURCE_STATUS_LABELS.get(
                source.get("status"), source.get("status") or "—"
            ),
            "records_seen": source.get("records_seen") or 0,
            "records_new": source.get("records_new") or 0,
            "records_known": source.get("records_known") or 0,
            "gap_summary": source_gap_summary(source),
        }
        for source in content.get("sources", [])
    ]
    return {
        "subject": run_digest_subject(
            watch["name"],
            run["status"],
            trigger_reasons,
            counts["included"],
            counts["borderline"],
            counts["excluded"],
        ),
        "watch": {
            "id": watch.get("id"),
            "name": watch.get("name") or "",
            "question": watch.get("question") or "",
        },
        "run": {
            "id": run.get("id"),
            "status_label": RUN_STATUS_LABELS.get(run["status"], run["status"]),
            "mode_label": RUN_MODE_LABELS.get(run["mode"], run["mode"]),
            "trigger_label": TRIGGER_LABELS.get(
                run["trigger_type"], run["trigger_type"]
            ),
            "started_at_display": display_time(run.get("started_at")),
            "finished_at_display": display_time(run.get("finished_at")),
            "actual_cost_usd": run.get("actual_cost_usd") or "0.000000",
            "budget_limit_usd": run.get("budget_limit_usd") or "0.0000",
        },
        "counts": counts,
        "papers": papers,
        "remaining_count": max(
            0, len(content["actionable_papers"]) - RUN_EMAIL_PAPER_LIMIT
        ),
        "warnings": warnings,
        "sources": sources,
        "budget": content["budget"],
        "links": absolute_links(content["links"], config.app_base_url),
        "run_alert": RUN_ALERT in trigger_reasons,
    }


def render_run_email(
    content: dict,
    trigger_reasons: list[str],
    config: Settings,
) -> RenderedEmail:
    context = _run_email_context(content, trigger_reasons, config)
    return RenderedEmail(
        subject=context["subject"],
        body_text=EMAIL_ENV.get_template("email/run_digest.txt").render(**context),
        body_html=EMAIL_ENV.get_template("email/run_digest.html").render(**context),
    )


def render_budget_alert_email(
    period: str,
    threshold: int,
    budget: dict,
    config: Settings,
) -> RenderedEmail:
    context = {
        "period": period,
        "threshold": threshold,
        "budget": budget,
        "settings_url": f"{config.app_base_url.rstrip('/')}/settings",
    }
    return RenderedEmail(
        subject=budget_alert_subject(period, threshold),
        body_text=EMAIL_ENV.get_template("email/budget_alert.txt").render(**context),
        body_html=EMAIL_ENV.get_template("email/budget_alert.html").render(**context),
    )


def render_test_email(config: Settings) -> RenderedEmail:
    context = {
        "settings_url": f"{config.app_base_url.rstrip('/')}/settings",
    }
    return RenderedEmail(
        subject="[ResearchFlow] 测试邮件",
        body_text=EMAIL_ENV.get_template("email/test_email.txt").render(**context),
        body_html=EMAIL_ENV.get_template("email/test_email.html").render(**context),
    )
