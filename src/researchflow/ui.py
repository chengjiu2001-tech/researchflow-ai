import json
import uuid
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlparse

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.api.watches import Schedule as ScheduleConfig
from researchflow.api.watches import WatchCreate
from researchflow.db import get_session
from researchflow.enums import NotificationKind, NotificationStatus
from researchflow.models import (
    DatasetVersion,
    Digest,
    Notification,
    Paper,
    PlanVersion,
    Run,
    RunPaper,
    RunSource,
    RunStage,
    SourceCheckpoint,
    Watch,
    WatchPaper,
)
from researchflow.runtime import Services
from researchflow.services.app_settings import (
    AppSettingsError,
    format_recipients,
    get_or_create_app_settings,
    parse_monthly_budget,
    parse_recipients,
)
from researchflow.services.budget import build_budget_snapshot
from researchflow.services.compiler import (
    FieldSpec,
    PlanDraft,
    PlanTimeRange,
    SourceQuery,
)
from researchflow.services.exports import load_export_papers
from researchflow.services.impact import live_decision_counts, preview_is_fresh
from researchflow.services.notifications import (
    NotificationError,
    retry_notification,
    send_test_email,
)
from researchflow.services.plans import PlanError, edit_plan
from researchflow.services.reviews import ReviewError, review_borderline_paper
from researchflow.services.runs import RUN_STAGE_NAMES
from researchflow.services.scheduling import next_occurrence, parse_schedule

router = APIRouter(include_in_schema=False)
SessionDep = Annotated[AsyncSession, Depends(get_session)]
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
DISPLAY_TZ = timezone(timedelta(hours=8))
PAPER_STATUSES = ("ALL", "INCLUDED", "EXCLUDED", "BORDERLINE", "PENDING", "FAILED")
REVIEW_LABELS = {"INCLUDED": "已纳入", "EXCLUDED": "已排除"}
REVIEW_ERRORS = {
    "INVALID_REVIEW_DECISION": "审核结论无效。",
    "WATCH_NOT_FOUND": "主题不存在。",
    "PAPER_NOT_IN_WATCH": "该论文不属于此主题。",
    "PAPER_NOT_BORDERLINE": "只有 Borderline 论文可以人工审核。",
    "SCREENING_CONTEXT_NOT_FOUND": "找不到该论文的筛选上下文，无法记录审核。",
    "NOTE_TOO_LONG": "审核备注不能超过 2000 字。",
}


def local_time(value: datetime | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(DISPLAY_TZ).strftime("%Y-%m-%d %H:%M")


def safe_http_url(value: str | None) -> str:
    if not value:
        return ""
    parsed = urlparse(value)
    if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
        return value
    return ""


templates.env.filters["local_time"] = local_time
templates.env.filters["safe_http_url"] = safe_http_url

PLAN_ACTION_ERRORS = {
    "plan-stale": "计划已更新或不是最新版本，请刷新页面后重试。",
    "plan-archived": "该主题已归档，不能修改计划。",
    "plan-not-found": "找不到该计划版本。",
}
PLAN_EDIT_ERRORS = {
    "WATCH_ARCHIVED": "该主题已归档，不能修改计划。",
    "PLAN_VERSION_STALE": "计划已更新，请刷新后重试。",
    "PLAN_NOT_FOUND": "找不到该计划版本。",
}
SOURCE_LABELS = {"openalex": "OpenAlex", "arxiv": "arXiv"}
NOTIFICATION_KIND_LABELS = {
    NotificationKind.RUN_DIGEST.value: "运行摘要",
    NotificationKind.BUDGET_ALERT.value: "预算告警",
}
NOTIFICATION_STATUS_LABELS = {
    NotificationStatus.PENDING.value: "待发送",
    NotificationStatus.SENDING.value: "发送中",
    NotificationStatus.SENT.value: "已发送",
    NotificationStatus.FAILED.value: "失败（重试耗尽）",
    NotificationStatus.SKIPPED.value: "已跳过",
}
SKIP_REASON_LABELS = {
    "SMTP_NOT_CONFIGURED": "SMTP 未配置",
    "NO_RECIPIENTS": "未配置收件人",
    "ALERTS_DISABLED": "相关通知开关已关闭",
    "DELIVERY_INTERRUPTED": "投递中断，已停止重试",
}
TEST_EMAIL_ERRORS = {
    "SMTP_NOT_CONFIGURED": "SMTP 尚未配置完整，请检查 .env 中的 SMTP_* 设置。",
    "NO_RECIPIENTS": "尚未配置收件人。",
    "TEST_EMAIL_TOO_SOON": "测试邮件发送过于频繁，请 60 秒后重试。",
    "TEST_EMAIL_FAILED": "测试邮件发送失败，请检查 SMTP 配置与网络。",
}
templates.env.globals["NOTIFICATION_KIND_LABELS"] = NOTIFICATION_KIND_LABELS
templates.env.globals["NOTIFICATION_STATUS_LABELS"] = NOTIFICATION_STATUS_LABELS
templates.env.globals["SKIP_REASON_LABELS"] = SKIP_REASON_LABELS


def _new_watch_form() -> dict:
    return {
        "name": "",
        "question": "",
        "description": "",
        "sources": ["openalex"],
        "time_from": "2024-01-01",
        "time_to": "",
        "frequency": "weekly",
        "day": "SUN",
        "time": "20:00",
        "catch_up": False,
        "weekly_usd": "3.0",
        "baseline_usd": "10.0",
        "hard_stop": True,
    }


def _validation_errors(exc: ValidationError) -> list[str]:
    messages = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error.get("loc", ()))
        messages.append(f"{location}: {error.get('msg', 'invalid value')}")
    return messages


def _lines(value: str) -> list[str]:
    return [line.strip() for line in value.splitlines() if line.strip()]


def _settings_form(app_settings) -> dict:
    return {
        "monthly_budget_enabled": app_settings.monthly_budget_enabled,
        "monthly_budget_usd": f"{app_settings.monthly_budget_usd:.2f}",
        "email_recipients": format_recipients(app_settings),
        "digest_email_enabled": app_settings.digest_email_enabled,
        "failure_alerts_enabled": app_settings.failure_alerts_enabled,
        "budget_alerts_enabled": app_settings.budget_alerts_enabled,
    }


async def _settings_context(
    session: AsyncSession,
    services: Services,
    *,
    form: dict | None = None,
    errors: list[str] | None = None,
    test_error: str = "",
    test_sent: bool = False,
    saved: bool = False,
) -> dict:
    app_settings = await get_or_create_app_settings(session)
    snapshot = await build_budget_snapshot(session, services.settings)
    return {
        "form": form if form is not None else _settings_form(app_settings),
        "errors": errors or [],
        "budget": snapshot.as_dict(),
        "smtp": services.email_sender.status,
        "test_error": (
            TEST_EMAIL_ERRORS.get(
                test_error, "测试邮件发送失败，请检查 SMTP 配置与网络。"
            )
            if test_error
            else ""
        ),
        "test_sent": test_sent,
        "saved": saved,
    }


def _digest_actionable_papers(content: dict) -> list[dict]:
    papers = []
    for item in content.get("actionable_papers") or []:
        if not isinstance(item, dict):
            continue
        paper = dict(item)
        doi = str(item.get("doi") or "").strip()
        arxiv_id = str(item.get("arxiv_id") or "").strip()
        paper["doi_url"] = (
            f"https://doi.org/{quote(doi, safe='/')}" if doi else ""
        )
        paper["arxiv_url"] = (
            f"https://arxiv.org/abs/{quote(arxiv_id, safe='/')}"
            if arxiv_id
            else ""
        )
        paper["link_url"] = safe_http_url(item.get("url"))
        authors = item.get("authors") or []
        paper["authors_text"] = "、".join(str(author) for author in authors)
        papers.append(paper)
    return papers


def _source_queries(plan_json: dict) -> dict[str, str]:
    return {
        query.get("source", ""): query.get("query", "")
        for query in plan_json.get("source_queries", [])
        if isinstance(query, dict)
    }


def _source_rationales(plan_json: dict) -> dict[str, str]:
    return {
        query.get("source", ""): query.get("rationale", "")
        for query in plan_json.get("source_queries", [])
        if isinstance(query, dict)
    }


def _plan_edit_context(watch: Watch, plan: PlanVersion) -> dict:
    plan_json = plan.plan_json if isinstance(plan.plan_json, dict) else {}
    queries = _source_queries(plan_json)
    return {
        "watch": watch,
        "plan": plan,
        "next_version": plan.version + 1,
        "is_active": plan.status == "ACTIVE",
        "form": {
            "topic": plan_json.get("topic", ""),
            "summary": plan_json.get("summary", ""),
            "concepts": "\n".join(plan_json.get("concepts", [])),
            "time_from": (plan_json.get("time_range") or {}).get("from") or "",
            "time_to": (plan_json.get("time_range") or {}).get("to") or "",
            "inclusion_rules": "\n".join(plan_json.get("inclusion_rules", [])),
            "exclusion_rules": "\n".join(plan_json.get("exclusion_rules", [])),
            "field_schema_json": json.dumps(
                plan_json.get("field_schema", []),
                ensure_ascii=False,
                indent=2,
            ),
            "queries": {source: queries.get(source, "") for source in watch.sources},
        },
        "source_labels": SOURCE_LABELS,
        "errors": [],
    }


@router.get("/", response_class=HTMLResponse)
async def index(request: Request, session: SessionDep):
    services = request.app.state.services
    await get_or_create_app_settings(session)
    snapshot = await build_budget_snapshot(session, services.settings)
    watches = (
        await session.scalars(select(Watch).order_by(Watch.created_at.desc()))
    ).all()
    return templates.TemplateResponse(
        request,
        "index.html",
        {"watches": watches, "budget": snapshot.as_dict()},
    )


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, session: SessionDep):
    context = await _settings_context(
        session,
        request.app.state.services,
        test_error=request.query_params.get("test_error", ""),
        test_sent=request.query_params.get("test_sent") == "1",
        saved=request.query_params.get("saved") == "1",
    )
    return templates.TemplateResponse(request, "settings.html", context)


@router.post("/settings")
async def save_settings_form(
    request: Request,
    session: SessionDep,
    monthly_budget_enabled: Annotated[str | None, Form()] = None,
    monthly_budget_usd: Annotated[str, Form()] = "",
    email_recipients: Annotated[str, Form()] = "",
    digest_email_enabled: Annotated[str | None, Form()] = None,
    failure_alerts_enabled: Annotated[str | None, Form()] = None,
    budget_alerts_enabled: Annotated[str | None, Form()] = None,
):
    errors: list[str] = []
    recipients: list[str] = []
    monthly_budget = None
    try:
        recipients = parse_recipients(email_recipients)
    except AppSettingsError as exc:
        errors.append(exc.message)
    try:
        monthly_budget = parse_monthly_budget(monthly_budget_usd)
    except AppSettingsError as exc:
        errors.append(exc.message)

    if errors:
        form = {
            "monthly_budget_enabled": bool(monthly_budget_enabled),
            "monthly_budget_usd": monthly_budget_usd,
            "email_recipients": email_recipients,
            "digest_email_enabled": bool(digest_email_enabled),
            "failure_alerts_enabled": bool(failure_alerts_enabled),
            "budget_alerts_enabled": bool(budget_alerts_enabled),
        }
        context = await _settings_context(
            session,
            request.app.state.services,
            form=form,
            errors=errors,
        )
        await session.rollback()
        return templates.TemplateResponse(
            request, "settings.html", context, status_code=422
        )

    app_settings = await get_or_create_app_settings(session, for_update=True)
    app_settings.monthly_budget_enabled = bool(monthly_budget_enabled)
    app_settings.monthly_budget_usd = monthly_budget
    app_settings.email_recipients_json = recipients
    app_settings.digest_email_enabled = bool(digest_email_enabled)
    app_settings.failure_alerts_enabled = bool(failure_alerts_enabled)
    app_settings.budget_alerts_enabled = bool(budget_alerts_enabled)
    await session.commit()
    return RedirectResponse("/settings?saved=1", status_code=303)


@router.post("/settings/test-email")
async def settings_test_email(request: Request, session: SessionDep):
    try:
        await send_test_email(session, request.app.state.services)
    except NotificationError as exc:
        return RedirectResponse(
            f"/settings?test_error={quote(exc.code)}",
            status_code=303,
        )
    return RedirectResponse("/settings?test_sent=1", status_code=303)


@router.get("/notifications", response_class=HTMLResponse)
async def notifications_page(request: Request, session: SessionDep):
    notifications = list(
        await session.scalars(
            select(Notification)
            .order_by(Notification.created_at.desc())
            .limit(100)
        )
    )
    watch_ids = {
        item.watch_id for item in notifications if item.watch_id is not None
    }
    watch_names: dict[uuid.UUID, str] = {}
    if watch_ids:
        rows = await session.execute(
            select(Watch.id, Watch.name).where(Watch.id.in_(watch_ids))
        )
        watch_names = {watch_id: name for watch_id, name in rows}
    return templates.TemplateResponse(
        request,
        "notifications.html",
        {"notifications": notifications, "watch_names": watch_names},
    )


@router.post("/notifications/{notification_id}/retry")
async def retry_notification_form(
    notification_id: uuid.UUID,
    request: Request,
    session: SessionDep,
):
    try:
        notification = await retry_notification(
            session, notification_id, request.app.state.services
        )
    except NotificationError as exc:
        status_code = (
            404 if exc.code == "NOTIFICATION_NOT_FOUND" else 409
        )
        return JSONResponse(
            {
                "code": exc.code,
                "message": exc.message,
                "details": exc.details,
            },
            status_code=status_code,
        )
    return JSONResponse(
        {"id": str(notification.id), "status": notification.status}
    )


@router.get("/digests/{digest_id}", response_class=HTMLResponse)
async def digest_page(
    digest_id: uuid.UUID,
    request: Request,
    session: SessionDep,
):
    digest = await session.get(Digest, digest_id)
    if digest is None:
        raise HTTPException(status_code=404, detail="digest not found")
    content = (
        digest.content_json if isinstance(digest.content_json, dict) else {}
    )
    return templates.TemplateResponse(
        request,
        "digest.html",
        {
            "digest": digest,
            "content": content,
            "papers": _digest_actionable_papers(content),
        },
    )


@router.get("/watches/new", response_class=HTMLResponse)
async def new_watch_page(request: Request):
    return templates.TemplateResponse(
        request,
        "watch_new.html",
        {
            "form": _new_watch_form(),
            "sources": ["openalex", "arxiv"],
            "source_labels": SOURCE_LABELS,
            "errors": [],
        },
    )


@router.post("/watches/new")
async def create_watch_form(
    request: Request,
    session: SessionDep,
    name: Annotated[str, Form()] = "",
    question: Annotated[str, Form()] = "",
    description: Annotated[str, Form()] = "",
    sources: Annotated[list[str] | None, Form()] = None,
    time_from: Annotated[str, Form()] = "",
    time_to: Annotated[str, Form()] = "",
    frequency: Annotated[str, Form()] = "weekly",
    day: Annotated[str, Form()] = "SUN",
    time: Annotated[str, Form()] = "20:00",
    catch_up: Annotated[str | None, Form()] = None,
    weekly_usd: Annotated[str, Form()] = "3.0",
    baseline_usd: Annotated[str, Form()] = "10.0",
    hard_stop: Annotated[str | None, Form()] = None,
):
    form = {
        "name": name,
        "question": question,
        "description": description,
        "sources": sources or [],
        "time_from": time_from,
        "time_to": time_to,
        "frequency": frequency,
        "day": day,
        "time": time,
        "catch_up": bool(catch_up),
        "weekly_usd": weekly_usd,
        "baseline_usd": baseline_usd,
        "hard_stop": bool(hard_stop),
    }
    try:
        payload = WatchCreate(
            name=name,
            question=question,
            description=description,
            sources=sources or [],
            time_range={
                "from": time_from.strip() or None,
                "to": time_to.strip() or None,
            },
            schedule={
                "frequency": frequency,
                "day": day,
                "time": time,
                "timezone": "Asia/Shanghai",
                "catch_up": bool(catch_up),
            },
            budget={
                "weekly_usd": weekly_usd,
                "baseline_usd": baseline_usd,
                "hard_stop": bool(hard_stop),
            },
        )
    except ValidationError as exc:
        return templates.TemplateResponse(
            request,
            "watch_new.html",
            {
                "form": form,
                "sources": ["openalex", "arxiv"],
                "source_labels": SOURCE_LABELS,
                "errors": _validation_errors(exc),
            },
            status_code=422,
        )
    watch = Watch(
        name=payload.name,
        question=payload.question,
        description=payload.description,
        sources=payload.sources,
        time_range=payload.time_range.model_dump(by_alias=True, mode="json"),
        schedule_json=payload.schedule.model_dump(mode="json"),
        budget_json=payload.budget.model_dump(mode="json"),
        status="DRAFT",
    )
    session.add(watch)
    await session.commit()
    await session.refresh(watch)
    return RedirectResponse(f"/watches/{watch.id}?saved=created", status_code=303)


@router.get("/watches/{watch_id}/plans/{version}/edit", response_class=HTMLResponse)
async def plan_edit_page(
    watch_id: uuid.UUID,
    version: int,
    request: Request,
    session: SessionDep,
):
    watch = await session.get(Watch, watch_id)
    if watch is None:
        raise HTTPException(status_code=404, detail="watch not found")
    plan = await session.scalar(
        select(PlanVersion).where(
            PlanVersion.watch_id == watch_id,
            PlanVersion.version == version,
        )
    )
    if plan is None:
        raise HTTPException(status_code=404, detail="plan not found")
    if watch.status == "ARCHIVED":
        return RedirectResponse(
            f"/watches/{watch_id}?error=plan-archived", status_code=303
        )
    latest_version = await session.scalar(
        select(func.max(PlanVersion.version)).where(
            PlanVersion.watch_id == watch_id
        )
    )
    if latest_version != version:
        return RedirectResponse(
            f"/watches/{watch_id}?error=plan-stale", status_code=303
        )
    return templates.TemplateResponse(
        request, "plan_edit.html", _plan_edit_context(watch, plan)
    )


@router.post("/watches/{watch_id}/plans/{version}/edit")
async def save_plan_form(
    watch_id: uuid.UUID,
    version: int,
    request: Request,
    session: SessionDep,
    topic: Annotated[str, Form()] = "",
    summary: Annotated[str, Form()] = "",
    concepts: Annotated[str, Form()] = "",
    time_from: Annotated[str, Form()] = "",
    time_to: Annotated[str, Form()] = "",
    inclusion_rules: Annotated[str, Form()] = "",
    exclusion_rules: Annotated[str, Form()] = "",
    field_schema_json: Annotated[str, Form()] = "[]",
    query_openalex: Annotated[str, Form()] = "",
    query_arxiv: Annotated[str, Form()] = "",
):
    watch = await session.get(Watch, watch_id)
    if watch is None:
        raise HTTPException(status_code=404, detail="watch not found")
    plan = await session.scalar(
        select(PlanVersion).where(
            PlanVersion.watch_id == watch_id,
            PlanVersion.version == version,
        )
    )
    if plan is None:
        raise HTTPException(status_code=404, detail="plan not found")

    current_json = plan.plan_json if isinstance(plan.plan_json, dict) else {}
    query_values = {
        "openalex": query_openalex,
        "arxiv": query_arxiv,
    }
    rationale_by_source = _source_rationales(current_json)
    form = {
        "topic": topic,
        "summary": summary,
        "concepts": concepts,
        "time_from": time_from,
        "time_to": time_to,
        "inclusion_rules": inclusion_rules,
        "exclusion_rules": exclusion_rules,
        "field_schema_json": field_schema_json,
        "queries": {
            source: query_values.get(source, "")
            for source in watch.sources
        },
    }
    errors: list[str] = []
    try:
        schema_data = json.loads(field_schema_json)
        if not isinstance(schema_data, list):
            raise ValueError("field_schema_json must be a JSON array")
        field_schema = [FieldSpec.model_validate(item) for item in schema_data]
        draft = PlanDraft(
            topic=topic.strip(),
            summary=summary.strip(),
            concepts=_lines(concepts),
            sources=list(watch.sources),
            time_range=PlanTimeRange(
                from_=time_from.strip() or None,
                to=time_to.strip() or None,
            ),
            source_queries=[
                SourceQuery(
                    source=source,
                    query=query_values.get(source, "").strip(),
                    rationale=rationale_by_source.get(source, ""),
                )
                for source in watch.sources
            ],
            inclusion_rules=_lines(inclusion_rules),
            exclusion_rules=_lines(exclusion_rules),
            field_schema=field_schema,
            estimated_yield=(
                current_json.get("estimated_yield", {})
                if isinstance(current_json.get("estimated_yield", {}), dict)
                else {}
            ),
        )
    except (ValidationError, ValueError, json.JSONDecodeError) as exc:
        if isinstance(exc, ValidationError):
            errors = _validation_errors(exc)
        else:
            errors = [str(exc)]
        context = _plan_edit_context(watch, plan)
        context["form"] = form
        context["errors"] = errors
        return templates.TemplateResponse(
            request, "plan_edit.html", context, status_code=422
        )

    try:
        new_plan = await edit_plan(
            session, watch_id, version, draft, allow_active=True
        )
    except PlanError as exc:
        return RedirectResponse(
            f"/watches/{watch_id}?error=plan-stale&code={exc.code}",
            status_code=303,
        )
    return RedirectResponse(
        f"/watches/{watch_id}?saved=plan&version={new_plan.version}",
        status_code=303,
    )


@router.get("/watches/{watch_id}", response_class=HTMLResponse)
async def watch_page(
    watch_id: uuid.UUID,
    request: Request,
    session: SessionDep,
):
    watch = await session.get(Watch, watch_id)
    if watch is None:
        raise HTTPException(status_code=404, detail="watch not found")
    latest_plan = await session.scalar(
        select(PlanVersion)
        .where(PlanVersion.watch_id == watch.id)
        .order_by(PlanVersion.version.desc())
        .limit(1)
    )
    runs = (
        await session.scalars(
            select(Run)
            .where(Run.watch_id == watch.id)
            .order_by(Run.created_at.desc())
            .limit(20)
        )
    ).all()
    run_counts: dict[uuid.UUID, int] = {}
    run_known: dict[uuid.UUID, int] = {}
    digest_by_run: dict[uuid.UUID, Digest] = {}
    if runs:
        run_ids = [run.id for run in runs]
        count_rows = await session.execute(
            select(RunPaper.run_id, func.count())
            .where(RunPaper.run_id.in_(run_ids))
            .group_by(RunPaper.run_id)
        )
        run_counts = {run_id: count for run_id, count in count_rows}
        known_rows = await session.execute(
            select(RunSource.run_id, func.coalesce(func.sum(RunSource.records_known), 0))
            .where(RunSource.run_id.in_(run_ids))
            .group_by(RunSource.run_id)
        )
        run_known = {run_id: int(count) for run_id, count in known_rows}
        digest_rows = (
            await session.scalars(
                select(Digest).where(Digest.run_id.in_(run_ids))
            )
        ).all()
        digest_by_run = {digest.run_id: digest for digest in digest_rows}
    datasets = (
        await session.scalars(
            select(DatasetVersion)
            .where(DatasetVersion.watch_id == watch.id)
            .order_by(DatasetVersion.version_number.desc())
        )
    ).all()
    checkpoints = (
        await session.scalars(
            select(SourceCheckpoint)
            .where(SourceCheckpoint.watch_id == watch.id)
            .order_by(SourceCheckpoint.source, SourceCheckpoint.created_at)
        )
    ).all()
    status_rows = await session.execute(
        select(WatchPaper.inclusion_status, func.count())
        .where(WatchPaper.watch_id == watch.id)
        .group_by(WatchPaper.inclusion_status)
    )
    status_counts = {status: count for status, count in status_rows}
    next_scheduled_at = None
    schedule_error = False
    try:
        schedule_spec = parse_schedule(watch.schedule_json)
        next_scheduled_at = next_occurrence(schedule_spec, datetime.now(UTC))
    except ValueError:
        schedule_error = True
    saved = request.query_params.get("saved", "")
    action_error = PLAN_ACTION_ERRORS.get(
        request.query_params.get("error", ""), ""
    )
    action_code = request.query_params.get("code", "")
    if action_code and not action_error:
        action_error = PLAN_EDIT_ERRORS.get(action_code, "计划未能保存，请重试。")
    schedule_saved = saved == "schedule"
    schedule_save_error = request.query_params.get("error") == "schedule"
    impact_preview = (
        latest_plan.impact_preview_json
        if latest_plan is not None
        and isinstance(latest_plan.impact_preview_json, dict)
        else {}
    )
    impact_counts_match = False
    if (
        latest_plan is not None
        and impact_preview
        and impact_preview.get("plan_version_id") == str(latest_plan.id)
    ):
        live_counts = await live_decision_counts(session, watch.id)
        impact_counts_match = (
            impact_preview.get("counts")
            == {
                "total": live_counts["total"],
                "auto": live_counts["auto"],
                "human": live_counts["human"],
            }
            and impact_preview.get("status_counts") == live_counts["status_counts"]
        )
    impact_preview_fresh = bool(
        latest_plan is not None
        and impact_preview
        and impact_preview.get("plan_version_id") == str(latest_plan.id)
        and impact_counts_match
        and preview_is_fresh(impact_preview)
    )
    return templates.TemplateResponse(
        request,
        "watch.html",
        {
            "watch": watch,
            "latest_plan": latest_plan,
            "runs": runs,
            "run_counts": run_counts,
            "run_known": run_known,
            "digest_by_run": digest_by_run,
            "datasets": datasets,
            "checkpoints": checkpoints,
            "status_counts": status_counts,
            "included_count": status_counts.get("INCLUDED", 0),
            "borderline_count": status_counts.get("BORDERLINE", 0),
            "excluded_count": status_counts.get("EXCLUDED", 0),
            "next_scheduled_at": next_scheduled_at,
            "schedule_error": schedule_error,
            "schedule_saved": schedule_saved,
            "schedule_save_error": schedule_save_error,
            "saved": saved,
            "saved_plan_version": request.query_params.get("version", ""),
            "action_error": action_error,
            "impact_preview": impact_preview,
            "impact_preview_fresh": impact_preview_fresh,
        },
    )


@router.post("/watches/{watch_id}/schedule")
async def update_watch_schedule(
    watch_id: uuid.UUID,
    session: SessionDep,
    frequency: Annotated[str, Form()] = "weekly",
    day: Annotated[str, Form()] = "SUN",
    time: Annotated[str, Form()] = "20:00",
    catch_up: Annotated[str | None, Form()] = None,
):
    watch = await session.get(Watch, watch_id)
    if watch is None:
        raise HTTPException(status_code=404, detail="watch not found")
    if watch.status == "ARCHIVED":
        return RedirectResponse(
            f"/watches/{watch_id}?error=schedule", status_code=303
        )
    try:
        schedule = ScheduleConfig(
            frequency=frequency,
            day=day,
            time=time,
            timezone="Asia/Shanghai",
            catch_up=bool(catch_up),
        )
    except ValidationError:
        return RedirectResponse(
            f"/watches/{watch_id}?error=schedule", status_code=303
        )
    watch.schedule_json = schedule.model_dump(mode="json")
    await session.commit()
    return RedirectResponse(f"/watches/{watch_id}?saved=schedule", status_code=303)


@router.get("/runs/{run_id}", response_class=HTMLResponse)
async def run_page(
    run_id: uuid.UUID,
    request: Request,
    session: SessionDep,
):
    run = await session.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")
    watch = await session.get(Watch, run.watch_id)
    stages = (
        await session.scalars(
            select(RunStage)
            .where(RunStage.run_id == run.id)
            .order_by(RunStage.stage)
        )
    ).all()
    stage_order = {name: index for index, name in enumerate(RUN_STAGE_NAMES)}
    stages = sorted(
        stages, key=lambda stage: stage_order.get(stage.stage, len(stage_order))
    )
    run_papers = (
        await session.scalars(select(RunPaper).where(RunPaper.run_id == run.id))
    ).all()
    sources = (
        await session.scalars(
            select(RunSource)
            .where(RunSource.run_id == run.id)
            .order_by(RunSource.source, RunSource.created_at)
        )
    ).all()
    counts = {
        "candidates": len(run_papers),
        "included": sum(1 for paper in run_papers if paper.screening_status == "INCLUDED"),
        "excluded": sum(1 for paper in run_papers if paper.screening_status == "EXCLUDED"),
        "borderline": sum(1 for paper in run_papers if paper.screening_status == "BORDERLINE"),
        "failed": sum(1 for paper in run_papers if paper.screening_status == "FAILED"),
        "pending": sum(1 for paper in run_papers if paper.screening_status == "PENDING"),
    }
    dataset = (
        await session.get(DatasetVersion, run.dataset_version_id)
        if run.dataset_version_id
        else None
    )
    digest = await session.scalar(
        select(Digest).where(Digest.run_id == run.id)
    )
    run_notification = (
        await session.scalar(
            select(Notification)
            .where(Notification.digest_id == digest.id)
            .order_by(Notification.created_at.desc())
            .limit(1)
        )
        if digest is not None
        else None
    )
    return templates.TemplateResponse(
        request,
        "run.html",
        {
            "run": run,
            "watch": watch,
            "stages": stages,
            "sources": sources,
            "counts": counts,
            "dataset": dataset,
            "digest": digest,
            "run_notification": run_notification,
        },
    )


@router.get("/watches/{watch_id}/papers", response_class=HTMLResponse)
async def papers_page(
    watch_id: uuid.UUID,
    request: Request,
    session: SessionDep,
):
    watch = await session.get(Watch, watch_id)
    if watch is None:
        raise HTTPException(status_code=404, detail="watch not found")
    status = request.query_params.get("status", "INCLUDED")
    if status not in PAPER_STATUSES:
        status = "INCLUDED"
    q = request.query_params.get("q", "").strip()[:200]
    statement = (
        select(WatchPaper, Paper)
        .join(Paper, Paper.id == WatchPaper.paper_id)
        .where(WatchPaper.watch_id == watch.id)
    )
    if status != "ALL":
        statement = statement.where(WatchPaper.inclusion_status == status)
    if q:
        statement = statement.where(Paper.title.ilike(f"%{q}%"))
    statement = (
        statement.order_by(
            Paper.publication_date.desc().nullslast(), Paper.title, Paper.id
        )
        .limit(200)
    )
    rows = (await session.execute(statement)).all()
    return templates.TemplateResponse(
        request,
        "papers.html",
        {
            "watch": watch,
            "rows": rows,
            "status": status,
            "q": q,
        },
    )


@router.get("/watches/{watch_id}/review", response_class=HTMLResponse)
async def review_page(
    watch_id: uuid.UUID,
    request: Request,
    session: SessionDep,
):
    watch = await session.get(Watch, watch_id)
    if watch is None:
        raise HTTPException(status_code=404, detail="watch not found")
    papers = await load_export_papers(session, watch.id, status="BORDERLINE")
    reviewed = request.query_params.get("reviewed", "")
    if reviewed not in REVIEW_LABELS:
        reviewed = ""
    error = REVIEW_ERRORS.get(request.query_params.get("error", ""), "")
    return templates.TemplateResponse(
        request,
        "review.html",
        {
            "watch": watch,
            "papers": papers,
            "reviewed": REVIEW_LABELS.get(reviewed, ""),
            "error": error,
        },
    )


@router.post("/watches/{watch_id}/papers/{paper_id}/review")
async def review_paper_form(
    watch_id: uuid.UUID,
    paper_id: uuid.UUID,
    session: SessionDep,
    decision: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
):
    if decision not in REVIEW_LABELS:
        return RedirectResponse(
            f"/watches/{watch_id}/review?error=INVALID_REVIEW_DECISION",
            status_code=303,
        )
    if len(note) > 2000:
        return RedirectResponse(
            f"/watches/{watch_id}/review?error=NOTE_TOO_LONG",
            status_code=303,
        )
    try:
        await review_borderline_paper(
            session,
            watch_id=watch_id,
            paper_id=paper_id,
            decision=decision,
            note=note,
        )
    except ReviewError as exc:
        return RedirectResponse(
            f"/watches/{watch_id}/review?error={exc.code}",
            status_code=303,
        )
    return RedirectResponse(
        f"/watches/{watch_id}/review?reviewed={decision}",
        status_code=303,
    )


@router.get("/datasets/{dataset_id}", response_class=HTMLResponse)
async def dataset_page(
    dataset_id: uuid.UUID,
    request: Request,
    session: SessionDep,
):
    dataset = await session.get(DatasetVersion, dataset_id)
    if dataset is None:
        raise HTTPException(status_code=404, detail="dataset not found")
    watch = await session.get(Watch, dataset.watch_id)
    return templates.TemplateResponse(
        request,
        "dataset.html",
        {"dataset": dataset, "watch": watch},
    )
