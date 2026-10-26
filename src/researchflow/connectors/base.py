import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol

import httpx

Sleep = Callable[[float], Awaitable[None]]


class ConnectorError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


@dataclass(frozen=True)
class SearchSpec:
    query: str
    date_from: date | None = None
    date_to: date | None = None
    cursor: str | None = None
    page_size: int = 25


@dataclass(frozen=True)
class SourcePaper:
    source: str
    source_record_id: str
    title: str
    abstract: str | None
    publication_date: date | None
    authors: list[str]
    doi: str | None
    arxiv_id: str | None
    url: str | None
    license: str | None
    oa_status: str | None
    venue: str | None
    source_updated_at: datetime | None
    raw: dict[str, Any]


@dataclass(frozen=True)
class SearchPage:
    papers: list[SourcePaper]
    next_cursor: str | None


@dataclass(frozen=True)
class ConnectorCapabilities:
    supports_date_filter: bool
    supports_cursor: bool
    max_page_size: int


class AcademicConnector(Protocol):
    name: str
    capabilities: ConnectorCapabilities

    async def search(self, spec: SearchSpec) -> SearchPage: ...


def _parse_retry_after(raw: str | None) -> float:
    if raw is None:
        return 1.0
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(seconds):
        return 1.0
    return max(0.0, seconds)


async def request_with_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, Any],
    headers: dict[str, str] | None = None,
    attempts: int = 3,
    sleep: Sleep = asyncio.sleep,
    before_attempt: Callable[[], Awaitable[None]] | None = None,
    min_retry_delay: float = 0.0,
) -> httpx.Response:
    """GET a URL, retrying transport failures, 429 responses, and 5xx responses.

    ``before_attempt`` is called before every request, including retries, so a
    connector can enforce a source-specific rate limit. ``min_retry_delay``
    additionally puts a floor under each retry wait; it is used by arXiv so a
    retry cannot undercut its three-second request interval.
    """
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    retry_floor = max(0.0, min_retry_delay)

    for attempt in range(attempts):
        if before_attempt is not None:
            await before_attempt()
        try:
            response = await client.get(url, params=params, headers=headers)
        except httpx.TransportError as exc:
            if attempt + 1 >= attempts:
                raise ConnectorError(f"transport error: {exc}") from exc
            await sleep(max(float(min(2**attempt, 8)), retry_floor))
            continue

        if response.status_code == 429:
            retry_after = _parse_retry_after(response.headers.get("retry-after"))
            if attempt + 1 < attempts:
                await sleep(max(min(retry_after, 30.0), retry_floor))
                continue
            raise ConnectorError("source rate limited", status_code=429, retry_after=retry_after)
        if response.status_code >= 500:
            if attempt + 1 < attempts:
                await sleep(max(float(min(2**attempt, 8)), retry_floor))
                continue
            raise ConnectorError("source server error", status_code=response.status_code)
        if response.status_code >= 400:
            raise ConnectorError(
                f"source HTTP {response.status_code}: {response.text[:300]}",
                status_code=response.status_code,
            )
        return response

    # The loop either returns or raises for every allowed attempt count.
    raise ConnectorError("request failed without a response")
