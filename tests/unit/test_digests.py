import uuid
from types import SimpleNamespace

from researchflow.services.digests import (
    ALERT_WARNING_CODES,
    NON_ALERT_WARNING_CODES,
    RUN_ALERT,
    RUN_SUMMARY,
    actionable_content,
    compute_trigger_reasons,
    effective_status,
    run_has_alert,
)


def run_paper(status: str):
    return SimpleNamespace(
        screening_status=status,
        paper_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
    )


def watch_paper(status: str, source: str = "AUTO"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        inclusion_status=status,
        decision_source=source,
    )


def settings(
    digest_email_enabled: bool = True,
    failure_alerts_enabled: bool = True,
):
    return SimpleNamespace(
        digest_email_enabled=digest_email_enabled,
        failure_alerts_enabled=failure_alerts_enabled,
    )


def test_effective_status_uses_human_watch_decision_and_falls_back():
    rp = run_paper("PENDING")
    assert effective_status(rp, None) == "PENDING"
    assert effective_status(rp, watch_paper("INCLUDED")) == "PENDING"
    assert (
        effective_status(rp, watch_paper("INCLUDED", "HUMAN")) == "INCLUDED"
    )


def test_alert_warning_codes_are_exact_and_backfill_is_non_alert():
    assert ALERT_WARNING_CODES == {
        "SOURCE_SEARCH_FAILED",
        "SOURCE_NOT_CONFIGURED",
        "SOURCE_SKIPPED",
        "PAGINATION_LIMIT_REACHED",
        "SCREENING_BATCH_FAILED",
        "BUDGET_LIMITED",
        "RUN_FAILED",
    }
    assert "BACKFILL_SCREENING" in NON_ALERT_WARNING_CODES
    assert not run_has_alert("COMPLETED", [{"code": "BACKFILL_SCREENING"}])
    assert not run_has_alert("COMPLETED", [{"code": "SOMETHING_NEW"}])
    assert run_has_alert("COMPLETED", [{"code": "PAGINATION_LIMIT_REACHED"}])
    assert run_has_alert("FAILED", [])


def test_compute_trigger_reasons_sends_every_terminal_run_and_merges_alerts():
    assert compute_trigger_reasons(
        "COMPLETED_WITH_WARNINGS",
        [{"code": "SOURCE_SEARCH_FAILED"}],
        app_settings=settings(),
    ) == [RUN_SUMMARY, RUN_ALERT]
    assert compute_trigger_reasons(
        "COMPLETED",
        [{"code": "BACKFILL_SCREENING"}],
        app_settings=settings(failure_alerts_enabled=True),
    ) == [RUN_SUMMARY]
    assert compute_trigger_reasons(
        "COMPLETED",
        [],
        app_settings=settings(),
    ) == [RUN_SUMMARY]
    assert compute_trigger_reasons(
        "COMPLETED",
        [],
        app_settings=settings(digest_email_enabled=False),
    ) == []
    assert compute_trigger_reasons(
        "FAILED",
        [],
        app_settings=settings(digest_email_enabled=False),
    ) == [RUN_ALERT]
    assert compute_trigger_reasons(
        "FAILED",
        [],
        app_settings=settings(failure_alerts_enabled=False),
    ) == [RUN_SUMMARY]
    assert compute_trigger_reasons(
        "CANCELLED",
        [{"code": "RUN_FAILED"}],
        app_settings=settings(),
    ) == []
    assert compute_trigger_reasons(
        "SCREENING",
        [],
        app_settings=settings(),
    ) == []


def test_actionable_content_uses_effective_status_fallback_and_order():
    included_paper = SimpleNamespace(
        id=uuid.uuid4(),
        title="Zeta memory",
        authors=["Ada"],
        publication_date=None,
        venue=None,
        url="https://example.org/z",
    )
    human_paper = SimpleNamespace(
        id=uuid.uuid4(),
        title="Alpha memory",
        authors=["Bob"],
        publication_date=None,
        venue=None,
        url=None,
    )
    borderline_paper = SimpleNamespace(
        id=uuid.uuid4(),
        title="Beta memory",
        authors=[],
        publication_date=None,
        venue=None,
        url=None,
    )
    pending_paper = SimpleNamespace(
        id=uuid.uuid4(),
        title="Pending",
        authors=[],
        publication_date=None,
        venue=None,
        url=None,
    )
    failed_paper = SimpleNamespace(
        id=uuid.uuid4(),
        title="Failed",
        authors=[],
        publication_date=None,
        venue=None,
        url=None,
    )
    rows = [
        (run_paper("INCLUDED"), included_paper, None),
        (run_paper("PENDING"), human_paper, watch_paper("INCLUDED", "HUMAN")),
        (run_paper("BORDERLINE"), borderline_paper, watch_paper("PENDING")),
        (run_paper("PENDING"), pending_paper, None),
        (run_paper("FAILED"), failed_paper, None),
    ]
    decision = SimpleNamespace(
        rationale="fits scope",
        confidence_band="HIGH",
    )
    watch_paper_id = rows[1][2].id
    identifiers = {
        borderline_paper.id: {"arxiv": "2501.00001"},
    }

    counts, papers = actionable_content(
        rows,
        {watch_paper_id: decision},
        identifiers,
    )

    assert counts == {
        "candidates": 5,
        "included": 2,
        "borderline": 1,
        "excluded": 0,
        "failed": 1,
        "pending": 2,
    }
    assert [paper["title"] for paper in papers] == [
        "Alpha memory",
        "Zeta memory",
        "Beta memory",
    ]
    assert papers[0]["watch_paper_id"] == str(watch_paper_id)
    assert papers[0]["rationale"] == "fits scope"
    assert papers[0]["confidence_band"] == "HIGH"
    assert papers[2]["arxiv_id"] == "2501.00001"
    assert papers[1]["watch_paper_id"] is None
