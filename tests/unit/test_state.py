import pytest

from researchflow.state import InvalidTransition, assert_run_transition


def test_baseline_happy_path_is_allowed():
    assert_run_transition("QUEUED", "RETRIEVING")
    assert_run_transition("RETRIEVING", "NORMALIZING")
    assert_run_transition("NORMALIZING", "SCREENING")
    assert_run_transition("SCREENING", "PUBLISHING")
    assert_run_transition("PUBLISHING", "COMPLETED_WITH_WARNINGS")


def test_cannot_skip_from_screening_to_completed():
    with pytest.raises(InvalidTransition):
        assert_run_transition("SCREENING", "COMPLETED")


def test_publishing_cannot_be_cancelled():
    with pytest.raises(InvalidTransition):
        assert_run_transition("PUBLISHING", "CANCELLED")


def test_terminal_states_are_terminal():
    for status in ("COMPLETED", "COMPLETED_WITH_WARNINGS", "FAILED", "CANCELLED"):
        with pytest.raises(InvalidTransition):
            assert_run_transition(status, "RETRIEVING")
