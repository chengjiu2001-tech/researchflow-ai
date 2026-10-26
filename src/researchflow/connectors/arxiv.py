import asyncio
import re
import xml.etree.ElementTree as ET
from datetime import UTC, date, datetime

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

ATOM = "http://www.w3.org/2005/Atom"
ARXIV = "http://arxiv.org/schemas/atom"
NS = {"atom": ATOM, "arxiv": ARXIV}
MAX_PAGE_SIZE = 100
MAX_XML_BYTES = 8 * 1024 * 1024


def _clean(text: str | None) -> str:
    return " ".join((text or "").split())


def _parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _split_arxiv_id(url: str) -> tuple[str, str]:
    label = url.strip().rsplit("/abs/", 1)[-1].rstrip("/")
    base = re.sub(r"v\d+$", "", label)
    return base, label


def _parse_feed(payload: bytes) -> ET.Element:
    if len(payload) > MAX_XML_BYTES:
        raise ConnectorError("arXiv response is too large")
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ConnectorError("arXiv response is not UTF-8 XML") from exc
    upper_text = text.upper()
    if "<!DOCTYPE" in upper_text or "<!ENTITY" in upper_text:
        raise ConnectorError("arXiv returned XML with a forbidden DTD or entity")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ConnectorError("arXiv returned invalid Atom XML") from exc
    if root.tag != f"{{{ATOM}}}feed":
        raise ConnectorError("arXiv returned an unexpected XML document")
    return root


class ArxivConnector:
    name = "arxiv"
    capabilities = ConnectorCapabilities(
        supports_date_filter=True,
        supports_cursor=True,
        max_page_size=MAX_PAGE_SIZE,
    )

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        base_url: str = "https://export.arxiv.org/api/query",
        user_agent: str = "ResearchFlowAI/0.1 (mailto:research@example.org)",
        min_interval: float = 3.0,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.client = client
        self.base_url = base_url
        self.user_agent = user_agent
        self.min_interval = max(0.0, min_interval)
        self.sleep = sleep
        self._throttle_lock = asyncio.Lock()
        self._request_lock = asyncio.Lock()
        self._last_attempt: float | None = None

    @classmethod
    def from_settings(
        cls,
        client: httpx.AsyncClient,
        settings: Settings,
        *,
        sleep: Sleep = asyncio.sleep,
    ) -> "ArxivConnector":
        """Build the production connector from configured base URL and user agent."""
        return cls(
            client,
            base_url=settings.arxiv_base_url,
            user_agent=settings.arxiv_user_agent,
            sleep=sleep,
        )

    async def _throttle(self) -> None:
        async with self._throttle_lock:
            loop = asyncio.get_running_loop()
            now = loop.time()
            if self._last_attempt is not None:
                wait = self.min_interval - (now - self._last_attempt)
                if wait > 0:
                    await self.sleep(wait)
            self._last_attempt = loop.time()

    async def search(self, spec: SearchSpec) -> SearchPage:
        page_size = max(1, min(spec.page_size, self.capabilities.max_page_size))
        start = self._start_cursor(spec.cursor)
        query = spec.query
        if spec.date_from or spec.date_to:
            start_date = (spec.date_from or date(1991, 1, 1)).strftime("%Y%m%d%H%M")
            end_date = (spec.date_to or datetime.now(UTC).date()).strftime("%Y%m%d2359")
            query = f"({query}) AND submittedDate:[{start_date} TO {end_date}]"
        params: dict[str, str | int] = {
            "search_query": query,
            "start": start,
            "max_results": page_size,
            "sortBy": "submittedDate",
            "sortOrder": "descending",
        }
        # arXiv asks clients to keep a single connection and to serialize requests.
        async with self._request_lock:
            response = await request_with_retry(
                self.client,
                self.base_url,
                params=params,
                headers={"User-Agent": self.user_agent},
                sleep=self.sleep,
                before_attempt=self._throttle,
                min_retry_delay=self.min_interval,
            )
        root = _parse_feed(response.content)
        entries = root.findall("atom:entry", NS)
        papers = [self._to_paper(entry) for entry in entries]
        next_cursor = str(start + len(entries)) if len(entries) == page_size else None
        return SearchPage(papers=papers, next_cursor=next_cursor)

    def _start_cursor(self, cursor: str | None) -> int:
        if not cursor:
            return 0
        try:
            start = int(cursor)
        except (TypeError, ValueError) as exc:
            raise ConnectorError("invalid arXiv start cursor") from exc
        if start < 0:
            raise ConnectorError("invalid arXiv start cursor")
        return start

    def _to_paper(self, entry: ET.Element) -> SourcePaper:
        raw_id = _clean(entry.findtext("atom:id", default="", namespaces=NS))
        base_id, label = _split_arxiv_id(raw_id)
        authors = [
            _clean(author.findtext("atom:name", default="", namespaces=NS))
            for author in entry.findall("atom:author", NS)
        ]
        links = entry.findall("atom:link", NS)
        landing = next(
            (
                link.get("href")
                for link in links
                if link.get("rel") == "alternate" and link.get("href")
            ),
            raw_id,
        )
        license_url = next(
            (
                link.get("href")
                for link in links
                if (link.get("rel") == "license" or link.get("title") == "license")
                and link.get("href")
            ),
            None,
        )
        published = _parse_datetime(entry.findtext("atom:published", default=None, namespaces=NS))
        updated = _parse_datetime(entry.findtext("atom:updated", default=None, namespaces=NS))
        doi = _clean(entry.findtext("arxiv:doi", default=None, namespaces=NS)) or None
        title = _clean(entry.findtext("atom:title", default="", namespaces=NS))
        summary = _clean(entry.findtext("atom:summary", default="", namespaces=NS))
        return SourcePaper(
            source="arxiv",
            source_record_id=label,
            title=title,
            abstract=summary or None,
            publication_date=published.date() if published else None,
            authors=[author for author in authors if author],
            doi=doi,
            arxiv_id=base_id,
            url=landing or None,
            license=license_url,
            oa_status="arxiv",
            venue=None,
            source_updated_at=updated,
            raw={
                "id": raw_id,
                "title": title,
                "summary": summary,
                "links": [dict(link.attrib) for link in links],
            },
        )
