import re
from datetime import date

from pydantic import BaseModel, ConfigDict, Field


class PlanTimeRange(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_: date | None = Field(default=None, alias="from")
    to: date | None = None


class SourceQuery(BaseModel):
    source: str
    query: str = Field(min_length=1, max_length=1000)
    rationale: str = ""


class FieldSpec(BaseModel):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{1,63}$")
    label: str = Field(min_length=1, max_length=100)
    type: str = Field(pattern=r"^(string|string_list|url|number|boolean|date)$")
    required: bool = False
    source_scope: str = Field(default="ABSTRACT", pattern=r"^(ABSTRACT|FULL_TEXT|EITHER)$")


class PlanDraft(BaseModel):
    topic: str = Field(min_length=1, max_length=300)
    summary: str = ""
    concepts: list[str] = Field(min_length=1)
    sources: list[str] = Field(min_length=1)
    time_range: PlanTimeRange
    source_queries: list[SourceQuery] = Field(min_length=1)
    inclusion_rules: list[str] = Field(min_length=1)
    exclusion_rules: list[str] = Field(min_length=1)
    field_schema: list[FieldSpec] = Field(min_length=1)
    estimated_yield: dict[str, int] = Field(default_factory=dict)


class PlanValidation(BaseModel):
    valid: bool
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


ARXIV_FIELD_PREFIX = re.compile(
    r"(?i)\b(?:all|ti|au|abs|co|jr|cat|rn|id|submittedDate|lastUpdatedDate)\s*:"
)
ARXIV_STYLE_PREFIX = re.compile(r"(?i)\b(?:all|ti|au|abs|co|cat)\s*:")
URL_SCHEME = re.compile(r"[a-z][a-z0-9+.-]*://")


def _contains_url(query: str) -> bool:
    # Compact whitespace so obfuscated forms such as "http ://" are still
    # detected, then reject any URI scheme, protocol-relative URL, or www URL.
    compacted = re.sub(r"\s+", "", query).lower()
    return (
        URL_SCHEME.search(compacted) is not None
        or "//" in compacted
        or "www." in compacted
    )


def compile_plan(draft: PlanDraft, allowed_sources: set[str]) -> PlanValidation:
    errors: list[str] = []
    warnings: list[str] = []

    sources = list(dict.fromkeys(draft.sources))
    if len(sources) != len(draft.sources):
        errors.append("sources must be unique")
    unknown = set(sources) - allowed_sources
    if unknown:
        errors.append(f"unsupported sources: {sorted(unknown)}")
    for source in sorted(allowed_sources - set(sources)):
        errors.append(f"allowed source not declared in sources: {source}")

    query_sources = {query.source for query in draft.source_queries}
    for source in sources:
        if source not in query_sources:
            errors.append(f"missing query for source: {source}")
    seen_query_sources: set[str] = set()
    for query in draft.source_queries:
        if query.source in seen_query_sources:
            errors.append(f"at most one query per source: duplicate {query.source}")
        seen_query_sources.add(query.source)
        if query.source not in sources:
            errors.append(f"query source not declared in sources: {query.source}")
        if _contains_url(query.query):
            errors.append(f"query for {query.source} must not contain a URL")
        if not query.query.strip():
            errors.append(f"query for {query.source} is empty")
        # Phase 0–1 uses a fixed two-source registry. Both sources support date
        # filters and cursor pagination; their query grammars still differ.
        if query.source == "arxiv" and not ARXIV_FIELD_PREFIX.search(query.query):
            errors.append(
                "arxiv query must use an arXiv field prefix such as all:"
            )
        if query.source == "openalex" and ARXIV_STYLE_PREFIX.search(query.query):
            errors.append(
                "openalex query must use OpenAlex search syntax, not arXiv field prefixes"
            )

    field_keys: set[str] = set()
    for field in draft.field_schema:
        if field.key in field_keys:
            errors.append(f"duplicate field key: {field.key}")
        field_keys.add(field.key)
        if field.source_scope == "FULL_TEXT":
            warnings.append(
                f"field {field.key} requires full text; Phase 0-1 will not fill it"
            )

    if draft.time_range.from_ and draft.time_range.to:
        if draft.time_range.from_ > draft.time_range.to:
            errors.append("time_range.from is after time_range.to")
    for key, value in draft.estimated_yield.items():
        if value < 0:
            errors.append(f"estimated_yield.{key} must be non-negative")

    return PlanValidation(valid=not errors, errors=errors, warnings=warnings)
