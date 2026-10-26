from researchflow.enums import RunStatus


class InvalidTransition(RuntimeError):
    pass


RUN_TRANSITIONS: dict[str, set[str]] = {
    RunStatus.QUEUED.value: {
        RunStatus.RETRIEVING.value,
        RunStatus.CANCELLED.value,
        RunStatus.FAILED.value,
    },
    RunStatus.RETRIEVING.value: {
        RunStatus.NORMALIZING.value,
        RunStatus.FAILED.value,
        RunStatus.CANCELLED.value,
    },
    RunStatus.NORMALIZING.value: {
        RunStatus.SCREENING.value,
        RunStatus.FAILED.value,
        RunStatus.CANCELLED.value,
    },
    RunStatus.SCREENING.value: {
        RunStatus.EXTRACTING.value,
        RunStatus.PUBLISHING.value,  # Phase 1 candidate snapshot; Phase 2 uses EXTRACTING.
        RunStatus.FAILED.value,
        RunStatus.CANCELLED.value,
    },
    RunStatus.EXTRACTING.value: {
        RunStatus.VERIFYING.value,
        RunStatus.PUBLISHING.value,
        RunStatus.FAILED.value,
        RunStatus.CANCELLED.value,
    },
    RunStatus.VERIFYING.value: {
        RunStatus.PUBLISHING.value,
        RunStatus.FAILED.value,
        RunStatus.CANCELLED.value,
    },
    RunStatus.PUBLISHING.value: {
        RunStatus.COMPLETED.value,
        RunStatus.COMPLETED_WITH_WARNINGS.value,
        RunStatus.FAILED.value,
    },
    RunStatus.COMPLETED.value: set(),
    RunStatus.COMPLETED_WITH_WARNINGS.value: set(),
    RunStatus.FAILED.value: set(),
    RunStatus.CANCELLED.value: set(),
}

TERMINAL_RUN_STATUSES = {
    RunStatus.COMPLETED.value,
    RunStatus.COMPLETED_WITH_WARNINGS.value,
    RunStatus.FAILED.value,
    RunStatus.CANCELLED.value,
}


def assert_run_transition(current: str, target: str) -> None:
    if target not in RUN_TRANSITIONS.get(current, set()):
        raise InvalidTransition(f"illegal run transition: {current} -> {target}")
