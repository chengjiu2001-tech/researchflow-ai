import asyncio
from datetime import UTC, date, datetime
from typing import Any

import httpx

from researchflow.config import Settings
from researchflow.connectors.base import (
    ConnectorCapabilities,
    ConnectorError,
    SearchPage,
    SearchSpec,
    Sleep,
    SourcePaper,
    request_with_retry,
)

MAX_PAGE_SIZE = 100


def _reconstruct_abstract(index: Any) -> str | None:
    if not isinstance(index, dict) or not index:
        return None
    positions: list[tuple[int, str]] = []
    for word, indexes in index.items():
        if not isinstance(word, str) or not isinstance(indexes, list):
            continue
        for position in indexes:
            if isinstance(position, bool):
                continue
            try:
                numeric_position = int(position)
            except (TypeError, ValueError):
                continue
            positions.append((numeric_position, word))
    if not positions:
        return None
    positions.sort(key=lambda item: item[0])
    return " ".join(word for _, word in positions)


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _optional_text(value: Any) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


class OpenAlexConnector:
    name = "openalex"

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        base_url: str = "https://api.openalex.org",
        api_key: str | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.client = client
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip() if api_key else None
        self.sleep = sleep
        # Cursor paging requires an OpenAlex API key. Without one, fall back to
        # numbered pages and advertise that cursor paging is unavailable.
        self.capabilities = ConnectorCapabilities(
            supports_date_filter=True,
            supports_cursor=bool(self.api_key),
            max_page_size=MAX_PAGE_SIZE,
        )

    @classmethod
    def from_settings(
        cls,
        client: httpx.AsyncClient,
        settings: Settings,
        *,
        sleep: Sleep = asyncio.sleep,
    ) -> "OpenAlexConnector":
        """Build the production connector from configured base URL and secret."""
        return cls(
            client,
            base_url=settings.openalex_base_url,
            api_key=settings.openalex_api_key.get_secret_value() or None,
            sleep=sleep,
        )

    async def search(self, spec: SearchSpec) -> SearchPage:
        page_size = max(1, min(spec.page_size, self.capabilities.max_page_size))
        filters = ["type:article"]
        if spec.date_from:
            filters.append(f"from_publication_date:{spec.date_from.isoformat()}")
        if spec.date_to:
            filters.append(f"to_publication_date:{spec.date_to.isoformat()}")
        params: dict[str, str | int] = {
            "search": spec.query,
            "per-page": page_size,
            "filter": ",".join(filters),
        }
        page = 1
        headers: dict[str, str] | None = None
        if self.api_key:
            # Keep the key out of the URL so httpx INFO request logs cannot
            # leak it; OpenAlex accepts the official Bearer form.
            headers = {"Authorization": f"Bearer {self.api_key}"}
            params["cursor"] = spec.cursor or "*"
        else:
            page = self._page_number(spec.cursor)
            params["page"] = page

        response = await request_with_retry(
            self.client,
            f"{self.base_url}/works",
            params=params,
            headers=headers,
            sleep=self.sleep,
        )
        try:
            payload = response.json()
        except ValueError as exc:
            raise ConnectorError("OpenAlex returned non-JSON") from exc
        if not isinstance(payload, dict):
            raise ConnectorError("OpenAlex returned an unexpected JSON document")
        raw_results = payload.get("results", [])
        if not isinstance(raw_results, list):
            raise ConnectorError("OpenAlex returned malformed results")
        papers: list[SourcePaper] = []
        for work in raw_results:
            if not isinstance(work, dict):
                raise ConnectorError("OpenAlex returned a malformed work record")
            papers.append(self._to_paper(work))

        meta = payload.get("meta")
        if not isinstance(meta, dict):
            meta = {}
        if self.api_key:
            raw_next_cursor = meta.get("next_cursor")
            next_cursor = (
                raw_next_cursor if isinstance(raw_next_cursor, str) and raw_next_cursor else None
            )
        else:
            next_cursor = None
            if len(papers) == page_size:
                count = meta.get("count")
                count_known = isinstance(count, int) and not isinstance(count, bool) and count >= 0
                if not count_known or page * page_size < count:
                    next_cursor = str(page + 1)
        return SearchPage(papers=papers, next_cursor=next_cursor)

    def _page_number(self, cursor: str | None) -> int:
        if not cursor:
            return 1
        try:
            page = int(cursor)
        except (TypeError, ValueError) as exc:
            raise ConnectorError("invalid OpenAlex page cursor") from exc
        if page < 1:
            raise ConnectorError("invalid OpenAlex page cursor")
        return page

    def _to_paper(self, work: dict[str, Any]) -> SourcePaper:
        location = _as_dict(work.get("primary_location"))
        source = _as_dict(location.get("source"))
        open_access = _as_dict(work.get("open_access"))
        authorships = work.get("authorships")
        if not isinstance(authorships, list):
            authorships = []
        authors: list[str] = []
        for authorship in authorships:
            if not isinstance(authorship, dict):
                continue
            author = _as_dict(authorship.get("author"))
            author_name = _optional_text(author.get("display_name"))
            if author_name:
                authors.append(author_name)

        raw_id = _optional_text(work.get("id"))
        source_record_id = raw_id.rstrip("/").rsplit("/", 1)[-1] if raw_id else ""
        title = _optional_text(work.get("title")) or _optional_text(work.get("display_name"))
        return SourcePaper(
            source="openalex",
            source_record_id=source_record_id,
            title=title or "",
            abstract=_reconstruct_abstract(work.get("abstract_inverted_index")),
            publication_date=_parse_date(work.get("publication_date")),
            authors=authors,
            doi=_optional_text(work.get("doi")),
            arxiv_id=None,
            url=_optional_text(location.get("landing_page_url")),
            license=_optional_text(location.get("license")),
            oa_status=_optional_text(open_access.get("oa_status")),
            venue=_optional_text(source.get("display_name")),
            source_updated_at=_parse_datetime(work.get("updated_date")),
            raw=work,
        )
