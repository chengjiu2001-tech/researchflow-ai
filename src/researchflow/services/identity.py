import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

DOI_PATTERN = re.compile(r"^10\.\d{4,9}/\S+$")
ARXIV_PATTERN = re.compile(
    r"^(?P<base>(?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7}))(?:v(?P<version>\d+))?$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ArxivId:
    base: str
    version: int | None


def normalize_doi(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = value.strip()
    cleaned = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:)", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip().rstrip(".,;")
    cleaned = cleaned.lower()
    return cleaned if DOI_PATTERN.match(cleaned) else None


def parse_arxiv_id(value: str | None) -> ArxivId | None:
    if not value:
        return None
    cleaned = value.strip()
    cleaned = re.sub(
        r"^(?:https?://arxiv\.org/(?:abs|pdf)/|arxiv:)",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\.pdf$", "", cleaned, flags=re.IGNORECASE)
    match = ARXIV_PATTERN.match(cleaned)
    if match is None:
        return None
    version = int(match.group("version")) if match.group("version") else None
    return ArxivId(base=match.group("base").lower(), version=version)


def normalize_title(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    normalized = re.sub(r"[^\w\s]", " ", normalized, flags=re.UNICODE)
    return " ".join(normalized.split())


def content_hash(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()
