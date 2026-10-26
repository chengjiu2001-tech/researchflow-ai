import logging
from datetime import date
from pathlib import Path

import httpx
import pytest
import respx

from researchflow.config import Settings
from researchflow.connectors.arxiv import ArxivConnector
from researchflow.connectors.base import ConnectorError, SearchSpec
from researchflow.connectors.openalex import OpenAlexConnector

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


@pytest.mark.asyncio
@respx.mock
async def test_openalex_parses_abstract_cursor_and_identifiers():
    body = (FIXTURES / "openalex_page.json").read_text(encoding="utf-8")
    route = respx.get("https://api.openalex.org/works").mock(
        return_value=httpx.Response(200, text=body)
    )
    async with httpx.AsyncClient() as client:
        connector = OpenAlexConnector(
            client,
            base_url="https://api.openalex.org",
            api_key="test-key",
        )
        page = await connector.search(
            SearchSpec(
                query="agent memory",
                date_from=date(2024, 1, 1),
                date_to=date(2025, 12, 31),
                page_size=25,
            )
        )

    assert route.called
    assert page.next_cursor == "cursor-2"
    assert len(page.papers) == 1
    paper = page.papers[0]
    assert paper.source == "openalex"
    assert paper.source_record_id == "W100"
    assert paper.doi == "https://doi.org/10.1234/ABC"
    assert paper.abstract == "We study agent memory."
    assert paper.publication_date == date(2025, 2, 3)
    assert paper.authors == ["Ada Lovelace", "Grace Hopper"]
    request = route.calls[0].request
    assert connector.capabilities.supports_cursor is True
    assert "from_publication_date:2024-01-01" in request.url.params["filter"]
    assert "to_publication_date:2025-12-31" in request.url.params["filter"]
    assert request.url.params["cursor"] == "*"


@pytest.mark.asyncio
@respx.mock
async def test_openalex_without_key_uses_numbered_pages():
    body = (FIXTURES / "openalex_page.json").read_text(encoding="utf-8")
    route = respx.get("https://api.openalex.org/works").mock(
        return_value=httpx.Response(200, text=body)
    )
    async with httpx.AsyncClient() as client:
        connector = OpenAlexConnector(client, base_url="https://api.openalex.org")
        page = await connector.search(SearchSpec(query="agent memory", page_size=1))

    assert connector.capabilities.supports_cursor is False
    request = route.calls[0].request
    assert request.url.params["page"] == "1"
    assert "cursor" not in request.url.params
    assert page.next_cursor == "2"


@pytest.mark.asyncio
@respx.mock
async def test_openalex_from_settings_uses_configured_url_and_key():
    body = (FIXTURES / "openalex_page.json").read_text(encoding="utf-8")
    route = respx.get("https://openalex.test/works").mock(
        return_value=httpx.Response(200, text=body)
    )
    settings = Settings(
        _env_file=None,
        openalex_base_url="https://openalex.test",
        openalex_api_key="settings-key",
    )
    async with httpx.AsyncClient() as client:
        connector = OpenAlexConnector.from_settings(client, settings)
        page = await connector.search(SearchSpec(query="agent memory"))

    assert connector.base_url == "https://openalex.test"
    assert connector.api_key == "settings-key"
    assert connector.capabilities.supports_cursor is True
    assert page.next_cursor == "cursor-2"
    request = route.calls[0].request
    assert request.headers["Authorization"] == "Bearer settings-key"
    assert "api_key" not in request.url.params
    assert request.url.params["cursor"] == "*"


@pytest.mark.asyncio
@respx.mock
async def test_openalex_api_key_uses_bearer_header_and_is_not_logged(caplog):
    secret = "super-secret-openalex-key"
    body = (FIXTURES / "openalex_page.json").read_text(encoding="utf-8")
    route = respx.get("https://api.openalex.org/works").mock(
        return_value=httpx.Response(200, text=body)
    )
    async with httpx.AsyncClient() as client:
        connector = OpenAlexConnector(
            client,
            base_url="https://api.openalex.org",
            api_key=secret,
        )
        with caplog.at_level(logging.INFO, logger="httpx"):
            await connector.search(SearchSpec(query="agent memory"))

    request = route.calls[0].request
    assert request.headers["Authorization"] == f"Bearer {secret}"
    assert "api_key" not in request.url.params
    assert any("HTTP Request" in message for message in caplog.messages)
    assert secret not in caplog.text
    assert "Bearer" not in caplog.text


@pytest.mark.asyncio
@respx.mock
async def test_openalex_retries_rate_limit_then_succeeds_with_fake_sleep():
    body = (FIXTURES / "openalex_page.json").read_text(encoding="utf-8")
    route = respx.get("https://api.openalex.org/works").mock(
        side_effect=[
            httpx.Response(429, headers={"retry-after": "2"}),
            httpx.Response(200, text=body),
        ]
    )
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    async with httpx.AsyncClient() as client:
        connector = OpenAlexConnector(
            client,
            base_url="https://api.openalex.org",
            sleep=fake_sleep,
        )
        page = await connector.search(SearchSpec(query="agent memory"))

    assert route.call_count == 2
    assert delays == [2.0]
    assert page.papers[0].source_record_id == "W100"


@pytest.mark.asyncio
@respx.mock
async def test_openalex_repeated_5xx_exhausts_retries_with_fake_sleep():
    route = respx.get("https://api.openalex.org/works").mock(return_value=httpx.Response(503))
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    async with httpx.AsyncClient() as client:
        connector = OpenAlexConnector(
            client,
            base_url="https://api.openalex.org",
            sleep=fake_sleep,
        )
        with pytest.raises(ConnectorError) as excinfo:
            await connector.search(SearchSpec(query="agent memory"))

    assert route.call_count == 3
    assert delays == [1.0, 2.0]
    assert excinfo.value.status_code == 503


@pytest.mark.asyncio
@respx.mock
async def test_openalex_reconstructs_abstract_in_position_order():
    payload = {
        "meta": {"count": 1, "next_cursor": None},
        "results": [
            {
                "id": "https://openalex.org/W101",
                "abstract_inverted_index": {
                    "memory.": [3],
                    "agent": [2],
                    "We": [0],
                    "study": [1],
                },
            }
        ],
    }
    respx.get("https://api.openalex.org/works").mock(return_value=httpx.Response(200, json=payload))
    async with httpx.AsyncClient() as client:
        connector = OpenAlexConnector(client, base_url="https://api.openalex.org")
        page = await connector.search(SearchSpec(query="agent memory"))

    assert page.papers[0].abstract == "We study agent memory."


@pytest.mark.asyncio
@respx.mock
async def test_arxiv_parses_version_and_normalizes_whitespace():
    body = (FIXTURES / "arxiv_page.xml").read_text(encoding="utf-8")
    route = respx.get("https://export.arxiv.org/api/query").mock(
        return_value=httpx.Response(200, text=body)
    )
    async with httpx.AsyncClient() as client:
        connector = ArxivConnector(
            client,
            base_url="https://export.arxiv.org/api/query",
            min_interval=0,
        )
        page = await connector.search(
            SearchSpec(
                query="all:agent memory",
                date_from=date(2024, 1, 1),
                date_to=date(2025, 12, 31),
                page_size=25,
            )
        )

    assert route.called
    paper = page.papers[0]
    assert paper.source == "arxiv"
    assert paper.source_record_id == "2501.01234v2"
    assert paper.arxiv_id == "2501.01234"
    assert paper.doi == "10.1234/ABC"
    assert paper.title == "Memory Architectures for Long-Horizon Agents"
    assert "two-tier memory architecture" in paper.abstract
    assert "\n" not in paper.abstract
    assert paper.authors == ["Ada Lovelace", "Grace Hopper"]
    assert page.next_cursor is None
    search_query = route.calls[0].request.url.params["search_query"]
    assert "submittedDate:[202401010000 TO 202512312359]" in search_query


@pytest.mark.asyncio
@respx.mock
async def test_arxiv_from_settings_uses_configured_url_user_agent_and_interval():
    body = (FIXTURES / "arxiv_page.xml").read_text(encoding="utf-8")
    route = respx.get("https://arxiv.test/api/query").mock(
        return_value=httpx.Response(200, text=body)
    )
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    settings = Settings(
        _env_file=None,
        arxiv_base_url="https://arxiv.test/api/query",
        arxiv_user_agent="ResearchFlowTest/9.9 (mailto:test@example.org)",
    )
    async with httpx.AsyncClient() as client:
        connector = ArxivConnector.from_settings(client, settings, sleep=fake_sleep)
        page = await connector.search(SearchSpec(query="all:agent memory", page_size=25))

    assert connector.base_url == "https://arxiv.test/api/query"
    assert connector.user_agent == "ResearchFlowTest/9.9 (mailto:test@example.org)"
    assert connector.min_interval == 3.0
    assert page.papers[0].source_record_id == "2501.01234v2"
    request = route.calls[0].request
    assert request.headers["User-Agent"] == "ResearchFlowTest/9.9 (mailto:test@example.org)"
    assert delays == []


@pytest.mark.asyncio
@respx.mock
async def test_arxiv_retries_observe_min_interval():
    body = (FIXTURES / "arxiv_page.xml").read_text(encoding="utf-8")
    attempts = {"count": 0}

    def responder(request):
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(500)
        return httpx.Response(200, text=body)

    route = respx.get("https://export.arxiv.org/api/query").mock(side_effect=responder)
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    async with httpx.AsyncClient() as client:
        connector = ArxivConnector(
            client,
            base_url="https://export.arxiv.org/api/query",
            min_interval=3.0,
            sleep=fake_sleep,
        )
        page = await connector.search(SearchSpec(query="all:agent memory", page_size=25))

    assert len(route.calls) == 2
    assert page.papers[0].source_record_id == "2501.01234v2"
    assert any(delay >= 2.9 for delay in delays)


@pytest.mark.asyncio
@respx.mock
async def test_arxiv_uses_numeric_cursor_for_next_page():
    body = (FIXTURES / "arxiv_page.xml").read_text(encoding="utf-8")
    route = respx.get("https://export.arxiv.org/api/query").mock(
        return_value=httpx.Response(200, text=body)
    )
    async with httpx.AsyncClient() as client:
        connector = ArxivConnector(
            client,
            base_url="https://export.arxiv.org/api/query",
            min_interval=0,
        )
        page = await connector.search(
            SearchSpec(query="all:agent memory", cursor="25", page_size=1)
        )

    assert route.calls[0].request.url.params["start"] == "25"
    assert page.next_cursor == "26"


@pytest.mark.asyncio
@respx.mock
async def test_arxiv_rejects_xml_with_entity_declarations():
    body = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE feed [<!ENTITY injected "Hello">]>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry><id>http://arxiv.org/abs/2501.01234v1</id><title>&injected;</title></entry>
</feed>
"""
    route = respx.get("https://export.arxiv.org/api/query").mock(
        return_value=httpx.Response(200, text=body)
    )
    async with httpx.AsyncClient() as client:
        connector = ArxivConnector(
            client,
            base_url="https://export.arxiv.org/api/query",
            min_interval=0,
        )
        with pytest.raises(ConnectorError, match="forbidden DTD or entity"):
            await connector.search(SearchSpec(query="all:agent memory"))

    assert route.called


@pytest.mark.asyncio
@respx.mock
async def test_arxiv_rejects_non_utf8_xml_entity_declarations():
    body = """<?xml version="1.0" encoding="UTF-16"?>
<!DOCTYPE feed [<!ENTITY injected "Hello">]>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry><id>http://arxiv.org/abs/2501.01234v1</id><title>&injected;</title></entry>
</feed>
"""
    route = respx.get("https://export.arxiv.org/api/query").mock(
        return_value=httpx.Response(200, content=body.encode("utf-16"))
    )
    async with httpx.AsyncClient() as client:
        connector = ArxivConnector(
            client,
            base_url="https://export.arxiv.org/api/query",
            min_interval=0,
        )
        with pytest.raises(ConnectorError, match="not UTF-8"):
            await connector.search(SearchSpec(query="all:agent memory"))

    assert route.called
