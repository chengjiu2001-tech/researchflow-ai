from researchflow.config import Settings
from researchflow.services.digests import (
    RUN_ALERT,
    RUN_SUMMARY,
    budget_alert_subject,
    display_time,
    render_budget_alert_email,
    render_run_email,
    render_test_email,
    run_digest_subject,
    sanitize_subject,
    warning_summaries,
)


def make_settings() -> Settings:
    return Settings(
        _env_file=None,
        app_base_url="http://127.0.0.1:8000",
    )


def make_content() -> dict:
    papers = [
        {
            "paper_id": "paper-0",
            "watch_paper_id": "wp-0",
            "title": "<script>alert(1)</script> Dangerous",
            "authors": ["Ada", "Bob", "Cara", "Dan", "Eve", "Frank"],
            "publication_date": "2026-10-01",
            "venue": "Journal & Research",
            "doi": "10.1000/abc",
            "arxiv_id": None,
            "url": "javascript:alert(1)",
            "effective_status": "INCLUDED",
            "rationale": "Fits <b>scope</b>",
            "confidence_band": "HIGH",
        }
    ]
    for index in range(1, 22):
        papers.append(
            {
                "paper_id": f"paper-{index}",
                "watch_paper_id": f"wp-{index}",
                "title": f"Paper {index:02d}",
                "authors": ["Ada"],
                "publication_date": "2026-10-02",
                "venue": None,
                "doi": None,
                "arxiv_id": f"2501.{index:05d}",
                "url": "https://example.org/paper",
                "effective_status": "BORDERLINE",
                "rationale": "Needs review",
                "confidence_band": "MEDIUM",
            }
        )
    return {
        "version": 1,
        "watch": {"id": "watch-1", "name": "Agent <Memory>", "question": "How?"},
        "run": {
            "id": "run-1",
            "mode": "DELTA",
            "trigger_type": "SCHEDULE",
            "status": "COMPLETED_WITH_WARNINGS",
            "started_at": "2026-10-28T10:00:00+00:00",
            "finished_at": "2026-10-28T10:04:00+00:00",
            "actual_cost_usd": "0.012300",
            "budget_limit_usd": "3.0000",
            "warnings": [
                {
                    "code": "SOURCE_SEARCH_FAILED",
                    "message": "RAW_SECRET_TRACE https://internal.example/error",
                },
                {"code": "BACKFILL_SCREENING", "message": "raw backfill note"},
            ],
        },
        "counts": {
            "candidates": 22,
            "included": 1,
            "borderline": 21,
            "excluded": 0,
            "failed": 0,
            "pending": 0,
            "known_skipped": 40,
        },
        "actionable_papers": papers,
        "sources": [
            {
                "source": "openalex",
                "status": "PARTIAL",
                "records_seen": 50,
                "records_new": 22,
                "records_known": 40,
                "coverage_gap": {
                    "reason": "PAGINATION_LIMIT_REACHED",
                    "error": "RAW_SOURCE_ERROR",
                },
            },
            {
                "source": "arxiv",
                "status": "FAILED",
                "records_seen": 0,
                "records_new": 0,
                "records_known": 0,
                "coverage_gap": {"error": "RAW_ARXIV_ERROR"},
            },
        ],
        "budget": {
            "enabled": True,
            "period": "2026-10",
            "limit_usd": "30.00",
            "spent_usd": "2.10",
            "reserved_usd": "13.00",
            "committed_usd": "15.10",
            "available_usd": "14.90",
        },
        "links": {
            "watch": "/watches/watch-1",
            "run": "/runs/run-1",
            "review": "/watches/watch-1/review",
            "papers": "/watches/watch-1/papers",
            "dataset": None,
            "settings": "/settings",
            "digest": "/digests/digest-1",
        },
    }


def test_subjects_cover_summary_alert_failure_and_truncation():
    assert run_digest_subject("Agent memory", "COMPLETED", [], 2, 1, 7) == (
        "[ResearchFlow] Agent memory：2 纳入、1 待审核、7 排除"
    )
    assert run_digest_subject(
        "Agent memory",
        "COMPLETED_WITH_WARNINGS",
        [RUN_SUMMARY, RUN_ALERT],
        2,
        1,
        7,
    ) == "[ResearchFlow] Agent memory：检查需注意（2 纳入、1 待审核、7 排除）"
    assert run_digest_subject("Agent memory", "FAILED", [RUN_ALERT], 0, 0, 0) == (
        "[ResearchFlow] Agent memory：运行失败"
    )
    assert len(sanitize_subject("x" * 400)) == 200
    assert sanitize_subject("Agent\r\n  memory\t") == "Agent memory"
    assert "\n" not in run_digest_subject(
        "Very\nLong " * 40, "COMPLETED", [RUN_SUMMARY], 1, 0, 0
    )


def test_display_time_uses_shanghai_and_warning_summaries_are_controlled():
    assert display_time("2026-10-28T16:30:00+00:00") == "2026-10-29 00:30"
    summaries = warning_summaries(
        [
            {"code": "SOURCE_SEARCH_FAILED", "message": "RAW_SECRET"},
            {"code": "FUTURE_CODE", "message": "RAW_FUTURE"},
        ]
    )
    assert summaries == [
        {
            "code": "SOURCE_SEARCH_FAILED",
            "summary": "来源检索失败；该来源本次覆盖可能不完整。",
        },
        {"code": "FUTURE_CODE", "summary": "FUTURE_CODE"},
    ]


def test_run_email_html_escapes_and_links_are_absolute_and_safe():
    rendered = render_run_email(
        make_content(),
        [RUN_SUMMARY, RUN_ALERT],
        make_settings(),
    )

    assert "检查需注意" in rendered.subject
    assert "2026-10-28 18:00" in rendered.body_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered.body_html
    assert "<script>alert(1)</script>" not in rendered.body_html
    assert "Fits &lt;b&gt;scope&lt;/b&gt;" in rendered.body_html
    assert 'href="javascript:' not in rendered.body_html
    assert 'href="https://example.org/paper"' in rendered.body_html
    assert (
        'href="http://127.0.0.1:8000/digests/digest-1"'
        in rendered.body_html
    )
    assert 'href="https://doi.org/10.1000/abc"' in rendered.body_html
    assert "RAW_SECRET_TRACE" not in rendered.body_html
    assert "RAW_SOURCE_ERROR" not in rendered.body_html
    assert "RAW_ARXIV_ERROR" not in rendered.body_html
    assert "来源检索失败；该来源本次覆盖可能不完整。" in rendered.body_html
    assert "部分完成；原始错误仅见站内 digest。" in rendered.body_html
    assert "检索失败；原始错误仅见站内 digest。" in rendered.body_html
    assert "另有 2 篇" in rendered.body_html
    assert "Paper 19" in rendered.body_html
    assert "Paper 20" not in rendered.body_html
    assert "文本版本" not in rendered.body_text


def test_run_email_text_has_no_raw_warning_or_errors_and_caps_papers():
    rendered = render_run_email(
        make_content(),
        [RUN_SUMMARY],
        make_settings(),
    )

    assert rendered.subject == (
        "[ResearchFlow] Agent <Memory>：1 纳入、21 待审核、0 排除"
    )
    assert "Paper 19" in rendered.body_text
    assert "Paper 20" not in rendered.body_text
    assert "另有 2 篇" in rendered.body_text
    assert "Fits <b>scope</b>" in rendered.body_text
    assert "RAW_SECRET_TRACE" not in rendered.body_text
    assert "RAW_SOURCE_ERROR" not in rendered.body_text
    assert "http://127.0.0.1:8000/digests/digest-1" in rendered.body_text
    assert "自动发送" in rendered.body_text
    assert "<html>" not in rendered.body_text


def test_run_email_renders_zero_result_summary():
    content = make_content()
    content["counts"].update(
        candidates=0,
        included=0,
        borderline=0,
        excluded=0,
        failed=0,
        pending=0,
        known_skipped=40,
    )
    content["actionable_papers"] = []
    rendered = render_run_email(content, [RUN_SUMMARY], make_settings())

    assert rendered.subject == (
        "[ResearchFlow] Agent <Memory>：0 纳入、0 待审核、0 排除"
    )
    assert "本轮没有新增纳入或待审核论文" in rendered.body_html
    assert "本轮没有新增纳入或待审核论文" in rendered.body_text
    assert "已知跳过 40" in rendered.body_text


def test_budget_alert_and_test_email_are_rendered_without_credentials():
    budget = make_content()["budget"]
    alert = render_budget_alert_email("2026-10", 100, budget, make_settings())
    warning = render_budget_alert_email("2026-10", 80, budget, make_settings())
    test_email = render_test_email(make_settings())

    assert budget_alert_subject("2026-10", 80) == (
        "[ResearchFlow] 月度预算已使用 80%（2026-10）"
    )
    assert "[ResearchFlow] 月度预算已达上限" in alert.subject
    assert "新的付费计划/付费运行已被阻止" in alert.body_text
    assert "0 预算运行与 FUTURE_ONLY 计划批准不受影响" in alert.body_text
    assert "已排队或正在运行的 Run 可以继续" in alert.body_text
    assert "http://127.0.0.1:8000/settings" in alert.body_text
    assert "新付费工作已暂停" not in warning.body_text
    assert test_email.subject == "[ResearchFlow] 测试邮件"
    assert "SMTP 配置和邮件投递链路工作正常" in test_email.body_text
    assert "password" not in test_email.body_text.lower()
    assert "用户名" not in test_email.body_html
