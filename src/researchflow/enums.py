from enum import StrEnum


class WatchStatus(StrEnum):
    DRAFT = "DRAFT"
    PILOT_READY = "PILOT_READY"
    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    ARCHIVED = "ARCHIVED"


class PlanStatus(StrEnum):
    DRAFT = "DRAFT"
    VALIDATED = "VALIDATED"
    ACTIVE = "ACTIVE"
    SUPERSEDED = "SUPERSEDED"


class SchemaStatus(StrEnum):
    DRAFT = "DRAFT"
    ACTIVE = "ACTIVE"
    SUPERSEDED = "SUPERSEDED"


class RunMode(StrEnum):
    BASELINE = "BASELINE"
    DELTA = "DELTA"
    RECONCILE = "RECONCILE"
    BACKFILL = "BACKFILL"
    RETRY = "RETRY"


class RunStatus(StrEnum):
    QUEUED = "QUEUED"
    RETRIEVING = "RETRIEVING"
    NORMALIZING = "NORMALIZING"
    SCREENING = "SCREENING"
    EXTRACTING = "EXTRACTING"
    VERIFYING = "VERIFYING"
    PUBLISHING = "PUBLISHING"
    COMPLETED = "COMPLETED"
    COMPLETED_WITH_WARNINGS = "COMPLETED_WITH_WARNINGS"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class StageStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class SourceRunStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class ScreeningStatus(StrEnum):
    PENDING = "PENDING"
    INCLUDED = "INCLUDED"
    EXCLUDED = "EXCLUDED"
    BORDERLINE = "BORDERLINE"
    FAILED = "FAILED"


class Decision(StrEnum):
    INCLUDE = "INCLUDE"
    EXCLUDE = "EXCLUDE"
    BORDERLINE = "BORDERLINE"


class DecisionSource(StrEnum):
    AUTO = "AUTO"
    HUMAN = "HUMAN"


class ConfidenceBand(StrEnum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class Presence(StrEnum):
    PRESENT = "PRESENT"
    NOT_REPORTED = "NOT_REPORTED"
    NOT_IN_SCOPE = "NOT_IN_SCOPE"
    UNAVAILABLE = "UNAVAILABLE"
    CONFLICT = "CONFLICT"


class Verification(StrEnum):
    UNCHECKED = "UNCHECKED"
    RULES_PASSED = "RULES_PASSED"
    LLM_CHECKED = "LLM_CHECKED"
    HUMAN_VERIFIED = "HUMAN_VERIFIED"
    FLAGGED = "FLAGGED"
    HUMAN_REJECTED = "HUMAN_REJECTED"


class SourceScope(StrEnum):
    ABSTRACT = "ABSTRACT"
    FULL_TEXT = "FULL_TEXT"
    EITHER = "EITHER"


class ReviewStatus(StrEnum):
    OPEN = "OPEN"
    DEFERRED = "DEFERRED"
    APPROVED = "APPROVED"
    CORRECTED = "CORRECTED"
    REJECTED = "REJECTED"
    SUPERSEDED = "SUPERSEDED"


class ReviewSeverity(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class DatasetStatus(StrEnum):
    AUTO_PUBLISHED = "AUTO_PUBLISHED"
    REVIEWED = "REVIEWED"
    SUPERSEDED = "SUPERSEDED"


class JobStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class NotificationKind(StrEnum):
    RUN_DIGEST = "RUN_DIGEST"
    BUDGET_ALERT = "BUDGET_ALERT"


class NotificationStatus(StrEnum):
    PENDING = "PENDING"
    SENDING = "SENDING"
    SENT = "SENT"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
