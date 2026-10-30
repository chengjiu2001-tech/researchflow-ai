import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from researchflow.enums import (
    ConfidenceBand,
    DatasetStatus,
    DecisionSource,
    JobStatus,
    PlanStatus,
    Presence,
    ReviewSeverity,
    ReviewStatus,
    RunMode,
    RunStatus,
    SchemaStatus,
    ScreeningStatus,
    SourceRunStatus,
    SourceScope,
    StageStatus,
    Verification,
    WatchStatus,
)


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class UUIDPkMixin:
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class Watch(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "watches"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    sources: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    time_range: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    schedule_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    budget_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default=WatchStatus.DRAFT.value, nullable=False)
    active_plan_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("plan_versions.id", use_alter=True, name="fk_watches_active_plan"),
        nullable=True,
    )
    active_schema_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("schema_versions.id", use_alter=True, name="fk_watches_active_schema"),
        nullable=True,
    )
    current_dataset_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("dataset_versions.id", use_alter=True, name="fk_watches_current_dataset"),
        nullable=True,
    )
    latest_reviewed_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("dataset_versions.id", use_alter=True, name="fk_watches_latest_reviewed"),
        nullable=True,
    )


class PlanVersion(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "plan_versions"
    __table_args__ = (
        UniqueConstraint("watch_id", "version", name="uq_plan_versions_watch_version"),
        Index(
            "uq_plan_versions_one_active",
            "watch_id",
            unique=True,
            postgresql_where=text("status = 'ACTIVE'"),
        ),
    )

    watch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("watches.id"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default=PlanStatus.DRAFT.value, nullable=False)
    plan_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    validation_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    pilot_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    impact_preview_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SchemaVersion(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "schema_versions"
    __table_args__ = (
        UniqueConstraint("watch_id", "version", name="uq_schema_versions_watch_version"),
        Index(
            "uq_schema_versions_one_active",
            "watch_id",
            unique=True,
            postgresql_where=text("status = 'ACTIVE'"),
        ),
    )

    watch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("watches.id"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    fields_json: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), default="extract.v1", nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), default=SchemaStatus.DRAFT.value, nullable=False
    )
    impact_preview_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Paper(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "papers"

    title: Mapped[str] = mapped_column(Text, nullable=False)
    abstract: Mapped[str | None] = mapped_column(Text, nullable=True)
    publication_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    venue: Mapped[str | None] = mapped_column(String(300), nullable=True)
    authors: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    license: Mapped[str | None] = mapped_column(String(200), nullable=True)
    oa_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    url: Mapped[str | None] = mapped_column(Text, nullable=True)


class PaperIdentifier(UUIDPkMixin, Base):
    __tablename__ = "paper_identifiers"
    __table_args__ = (
        UniqueConstraint(
            "namespace", "identifier", name="uq_paper_identifiers_namespace_identifier"
        ),
        Index("ix_paper_identifiers_paper_id", "paper_id"),
    )

    paper_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("papers.id"), nullable=False)
    namespace: Mapped[str] = mapped_column(String(32), nullable=False)
    identifier: Mapped[str] = mapped_column(String(300), nullable=False)
    is_primary: Mapped[bool] = mapped_column(default=False, nullable=False)


class PaperSource(UUIDPkMixin, Base):
    __tablename__ = "paper_sources"
    __table_args__ = (
        UniqueConstraint("source", "source_record_id", name="uq_paper_sources_source_record"),
    )

    paper_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("papers.id"), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    source_record_id: Mapped[str] = mapped_column(String(200), nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class PaperVersion(UUIDPkMixin, Base):
    __tablename__ = "paper_versions"
    __table_args__ = (
        UniqueConstraint(
            "paper_id",
            "version_source",
            "version_label",
            name="uq_paper_versions_paper_source_label",
        ),
    )

    paper_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("papers.id"), nullable=False)
    version_source: Mapped[str] = mapped_column(String(32), nullable=False)
    version_label: Mapped[str] = mapped_column(String(200), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retrieval_method: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class SourceRecordSnapshot(UUIDPkMixin, Base):
    __tablename__ = "source_record_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "source",
            "source_record_id",
            "raw_hash",
            name="uq_source_record_snapshots_source_record_hash",
        ),
    )

    source: Mapped[str] = mapped_column(String(32), nullable=False)
    source_record_id: Mapped[str] = mapped_column(String(200), nullable=False)
    raw_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    metadata_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    source_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    is_current: Mapped[bool] = mapped_column(default=True, nullable=False)


class WatchPaper(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "watch_papers"
    __table_args__ = (UniqueConstraint("watch_id", "paper_id", name="uq_watch_papers_watch_paper"),)

    watch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("watches.id"), nullable=False)
    paper_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("papers.id"), nullable=False)
    inclusion_status: Mapped[str] = mapped_column(
        String(32), default=ScreeningStatus.PENDING.value, nullable=False
    )
    decision_source: Mapped[str] = mapped_column(
        String(16), default=DecisionSource.AUTO.value, nullable=False
    )
    reading_status: Mapped[str] = mapped_column(String(32), default="UNREAD", nullable=False)
    last_evaluated_plan_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("plan_versions.id"), nullable=True
    )


class ScreeningDecision(UUIDPkMixin, Base):
    __tablename__ = "screening_decisions"

    watch_paper_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("watch_papers.id"), nullable=False)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"), nullable=False)
    plan_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("plan_versions.id"), nullable=False
    )
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    decision_source: Mapped[str] = mapped_column(
        String(16), default=DecisionSource.AUTO.value, nullable=False
    )
    criteria_hit: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    confidence_band: Mapped[str] = mapped_column(
        String(16), default=ConfidenceBand.MEDIUM.value, nullable=False
    )
    model_call_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("model_calls.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class Run(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "runs"
    __table_args__ = (
        Index(
            "uq_runs_one_active",
            "watch_id",
            unique=True,
            postgresql_where=text(
                "status NOT IN ('COMPLETED', 'COMPLETED_WITH_WARNINGS', 'FAILED', 'CANCELLED')"
            ),
        ),
        Index(
            "uq_runs_idempotency",
            "watch_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    watch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("watches.id"), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), default=RunMode.BASELINE.value, nullable=False)
    backfill_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    target_paper_ids: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    parent_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    trigger_type: Mapped[str] = mapped_column(String(16), default="MANUAL", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default=RunStatus.QUEUED.value, nullable=False)
    plan_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("plan_versions.id"), nullable=False
    )
    schema_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("schema_versions.id"), nullable=True
    )
    budget_limit_usd: Mapped[float] = mapped_column(Numeric(12, 4), default=10, nullable=False)
    estimated_cost_usd: Mapped[float] = mapped_column(Numeric(12, 6), default=0, nullable=False)
    actual_cost_usd: Mapped[float] = mapped_column(Numeric(12, 6), default=0, nullable=False)
    snapshot_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    warnings_json: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(default=False, nullable=False)
    dataset_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RunStage(UUIDPkMixin, Base):
    __tablename__ = "run_stages"
    __table_args__ = (UniqueConstraint("run_id", "stage", name="uq_run_stages_run_stage"),)

    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"), nullable=False)
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), default=StageStatus.PENDING.value, nullable=False
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_class: Mapped[str | None] = mapped_column(String(100), nullable=True)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)


class SourceCheckpoint(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "source_checkpoints"
    __table_args__ = (
        UniqueConstraint(
            "watch_id", "source", "query_hash", name="uq_source_checkpoints_query"
        ),
        Index("ix_source_checkpoints_watch_id", "watch_id"),
    )

    watch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("watches.id"), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    query_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    plan_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("plan_versions.id"), nullable=False
    )
    high_watermark: Mapped[date] = mapped_column(Date, nullable=False)
    overlap_days: Mapped[int] = mapped_column(Integer, default=14, nullable=False)
    last_success_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_reconciled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class RunSource(UUIDPkMixin, Base):
    __tablename__ = "run_sources"
    __table_args__ = (
        UniqueConstraint("run_id", "source", "query_hash", name="uq_run_sources_query"),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    query_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    window_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    window_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), default=SourceRunStatus.PENDING.value, nullable=False
    )
    records_seen: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    records_new: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    records_known: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    coverage_gap_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class RunPaper(UUIDPkMixin, Base):
    __tablename__ = "run_papers"
    __table_args__ = (UniqueConstraint("run_id", "paper_id", name="uq_run_papers_run_paper"),)

    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"), nullable=False)
    paper_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("papers.id"), nullable=False)
    screening_status: Mapped[str] = mapped_column(
        String(32), default=ScreeningStatus.PENDING.value, nullable=False
    )
    extraction_status: Mapped[str] = mapped_column(
        String(32), default="NOT_REQUESTED", nullable=False
    )
    fulltext_status: Mapped[str] = mapped_column(
        String(32), default="NOT_REQUESTED", nullable=False
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_class: Mapped[str | None] = mapped_column(String(100), nullable=True)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class ExtractionRecord(UUIDPkMixin, Base):
    __tablename__ = "extraction_records"

    watch_paper_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("watch_papers.id"), nullable=False)
    paper_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("paper_versions.id"), nullable=False
    )
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"), nullable=False)
    schema_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("schema_versions.id"), nullable=False
    )
    strategy: Mapped[str] = mapped_column(String(32), nullable=False)
    is_current: Mapped[bool] = mapped_column(default=True, nullable=False)
    supersedes_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("extraction_records.id"), nullable=True
    )
    model_call_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("model_calls.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class FieldValue(UUIDPkMixin, Base):
    __tablename__ = "field_values"
    __table_args__ = (
        Index(
            "uq_field_values_current",
            "watch_paper_id",
            "field_key",
            unique=True,
            postgresql_where=text("is_current"),
        ),
    )

    extraction_record_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("extraction_records.id"), nullable=False
    )
    watch_paper_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("watch_papers.id"), nullable=False)
    field_key: Mapped[str] = mapped_column(String(100), nullable=False)
    value_json: Mapped[object] = mapped_column(JSONB, nullable=True)
    presence: Mapped[str] = mapped_column(
        String(32), default=Presence.NOT_REPORTED.value, nullable=False
    )
    verification: Mapped[str] = mapped_column(
        String(32), default=Verification.UNCHECKED.value, nullable=False
    )
    confidence_band: Mapped[str] = mapped_column(
        String(16), default=ConfidenceBand.MEDIUM.value, nullable=False
    )
    source_scope: Mapped[str] = mapped_column(
        String(16), default=SourceScope.ABSTRACT.value, nullable=False
    )
    is_current: Mapped[bool] = mapped_column(default=True, nullable=False)
    superseded_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("field_values.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class EvidenceSpan(UUIDPkMixin, Base):
    __tablename__ = "evidence_spans"

    field_value_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("field_values.id"), nullable=False)
    paper_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("paper_versions.id"), nullable=False
    )
    quote: Mapped[str] = mapped_column(Text, nullable=False)
    quote_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    locator_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)


class ReviewItem(UUIDPkMixin, Base):
    __tablename__ = "review_items"
    __table_args__ = (
        Index(
            "uq_review_items_active",
            "entity_type",
            "entity_id",
            "reason_code",
            unique=True,
            postgresql_where=text("status IN ('OPEN', 'DEFERRED')"),
        ),
    )

    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id"), nullable=True)
    dataset_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("dataset_versions.id"), nullable=True
    )
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(100), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(
        String(16), default=ReviewSeverity.MEDIUM.value, nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), default=ReviewStatus.OPEN.value, nullable=False)
    metadata_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class ReviewAction(UUIDPkMixin, Base):
    __tablename__ = "review_actions"

    review_item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("review_items.id"), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    corrected_value_json: Mapped[object] = mapped_column(JSONB, nullable=True)
    note: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class DatasetVersion(UUIDPkMixin, Base):
    __tablename__ = "dataset_versions"
    __table_args__ = (
        UniqueConstraint("watch_id", "version_number", name="uq_dataset_versions_watch_version"),
    )

    watch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("watches.id"), nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), default=DatasetStatus.AUTO_PUBLISHED.value, nullable=False
    )
    counts_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    manifest_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class ModelCall(UUIDPkMixin, Base):
    __tablename__ = "model_calls"

    watch_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("watches.id"), nullable=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id"), nullable=True)
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    agent: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_model: Mapped[str] = mapped_column(String(64), nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cached_input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    thinking_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cost_usd: Mapped[float] = mapped_column(Numeric(14, 6), default=0, nullable=False)
    request_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class SourceCallLog(UUIDPkMixin, Base):
    __tablename__ = "source_call_logs"

    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id"), nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    endpoint: Mapped[str] = mapped_column(Text, nullable=False)
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    rate_limit_headers_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class Job(UUIDPkMixin, Base):
    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_claim", "status", "available_at"),)

    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default=JobStatus.PENDING.value, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class AppSettings(TimestampMixin, Base):
    __tablename__ = "app_settings"
    __table_args__ = (CheckConstraint("id = 1", name="ck_app_settings_singleton"),)

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    monthly_budget_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False
    )
    monthly_budget_usd: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("30.00"), nullable=False
    )
    email_recipients_json: Mapped[list] = mapped_column(
        JSONB, default=list, nullable=False
    )
    digest_email_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False
    )
    failure_alerts_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False
    )
    budget_alerts_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False
    )
    notifications_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    last_test_email_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class Digest(UUIDPkMixin, Base):
    __tablename__ = "digests"
    __table_args__ = (
        UniqueConstraint("run_id", name="uq_digests_run_id"),
        Index("ix_digests_watch_created", "watch_id", "created_at"),
    )

    watch_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("watches.id"), nullable=False
    )
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"), nullable=False)
    dataset_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("dataset_versions.id"), nullable=True
    )
    content_json: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class Notification(UUIDPkMixin, TimestampMixin, Base):
    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint("event_key", name="uq_notifications_event_key"),
        UniqueConstraint("digest_id", name="uq_notifications_digest_id"),
        Index("ix_notifications_status_created", "status", "created_at"),
        Index("ix_notifications_run_id", "run_id"),
        Index("ix_notifications_created_at", "created_at"),
    )

    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    event_key: Mapped[str] = mapped_column(String(300), nullable=False)
    watch_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("watches.id"), nullable=True
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("runs.id"), nullable=True
    )
    digest_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("digests.id"), nullable=True
    )
    recipients_json: Mapped[list] = mapped_column(JSONB, nullable=False)
    subject: Mapped[str] = mapped_column(String(500), nullable=False)
    body_text: Mapped[str] = mapped_column(Text, nullable=False)
    body_html: Mapped[str] = mapped_column(Text, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    skip_reason: Mapped[str | None] = mapped_column(String(100), nullable=True)
    metadata_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
