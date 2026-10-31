import json
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
import respx
from pydantic import BaseModel
from sqlalchemy import select

from researchflow.config import Settings
from researchflow.llm.gateway import (
    DeepSeekGateway,
    LLMError,
    LLMResult,
    LLMUsage,
    LLMValidationError,
    record_model_call,
)
from researchflow.models import ModelCall


class Answer(BaseModel):
    answer: str


class NoSleep:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def make_settings(**overrides) -> Settings:
    values = {
        "_env_file": None,
        "deepseek_api_key": "test-key",
        "deepseek_base_url": "https://api.deepseek.com",
    }
    values.update(overrides)
    return Settings(**values)


def success_response(content: str = '{"answer":"ok"}') -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chat-1",
            "model": "deepseek-flash",
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 1, "prompt_cache_hit_tokens": 0, "completion_tokens": 1},
        },
    )


@pytest.mark.asyncio
@respx.mock
async def test_gateway_parses_json_and_records_usage():
    route = respx.post("https://api.deepseek.com/chat/completions").mock(
        return_value=httpx.Response(
            200,
            headers={"x-request-id": "req-1"},
            json={
                "id": "chat-1",
                "model": "deepseek-flash-1017",
                "choices": [{"message": {"content": json.dumps({"answer": "ok"})}}],
                "usage": {
                    "prompt_tokens": 100,
                    "prompt_cache_hit_tokens": 80,
                    "completion_tokens": 20,
                },
            },
        )
    )
    settings = Settings(
        _env_file=None,
        deepseek_api_key="test-key",
        deepseek_base_url="https://api.deepseek.com",
    )
    async with httpx.AsyncClient() as client:
        gateway = DeepSeekGateway(settings, client=client)
        result = await gateway.complete_json(
            model="deepseek-flash",
            system="system",
            user="user",
            response_model=Answer,
        )

    assert route.called
    assert result.content == Answer(answer="ok")
    assert result.usage.input_tokens == 100
    assert result.usage.cached_input_tokens == 80
    assert result.usage.output_tokens == 20
    assert result.request_id == "req-1"
    assert result.cost_usd >= 0


@pytest.mark.asyncio
@respx.mock
async def test_gateway_retries_429_then_succeeds():
    class NoSleep:
        async def __call__(self, seconds: float) -> None:
            return None

    route = respx.post("https://api.deepseek.com/chat/completions").mock(
        side_effect=[
            httpx.Response(429, json={"error": {"message": "rate limit"}}),
            httpx.Response(
                200,
                json={
                    "id": "chat-2",
                    "model": "deepseek-flash",
                    "choices": [{"message": {"content": '{"answer":"ok"}'}}],
                    "usage": {
                        "prompt_tokens": 1,
                        "prompt_cache_hit_tokens": 0,
                        "completion_tokens": 1,
                    },
                },
            ),
        ]
    )
    settings = Settings(
        _env_file=None,
        deepseek_api_key="test-key",
        deepseek_base_url="https://api.deepseek.com",
    )
    async with httpx.AsyncClient() as client:
        gateway = DeepSeekGateway(settings, client=client, sleep=NoSleep())
        result = await gateway.complete_json(
            model="deepseek-flash", system="s", user="u", response_model=Answer
        )

    assert route.call_count == 2
    assert result.content.answer == "ok"


@pytest.mark.asyncio
@respx.mock
async def test_invalid_json_is_an_llm_error():
    respx.post("https://api.deepseek.com/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": "not json"}}],
                "usage": {},
            },
        )
    )
    settings = Settings(
        _env_file=None,
        deepseek_api_key="test-key",
        deepseek_base_url="https://api.deepseek.com",
    )
    async with httpx.AsyncClient() as client:
        gateway = DeepSeekGateway(settings, client=client)
        with pytest.raises(LLMError):
            await gateway.complete_json(
                model="deepseek-flash", system="s", user="u", response_model=Answer
            )


@pytest.mark.asyncio
@respx.mock
async def test_schema_invalid_response_carries_the_paid_usage_and_cost(monkeypatch):
    monkeypatch.setattr(
        "researchflow.llm.gateway.utcnow",
        lambda: datetime(2026, 10, 25, 12, 0, tzinfo=UTC),
    )
    respx.post("https://api.deepseek.com/chat/completions").mock(
        return_value=httpx.Response(
            200,
            headers={"x-request-id": "req-invalid-schema"},
            json={
                "id": "chat-invalid",
                "model": "deepseek-flash-1017",
                "choices": [{"message": {"content": '{"unexpected":"shape"}'}}],
                "usage": {
                    "prompt_tokens": 100,
                    "prompt_cache_hit_tokens": 80,
                    "completion_tokens": 20,
                },
            },
        )
    )
    async with httpx.AsyncClient() as client:
        gateway = DeepSeekGateway(make_settings(), client=client)
        with pytest.raises(LLMValidationError) as excinfo:
            await gateway.complete_json(
                model="deepseek-flash", system="s", user="u", response_model=Answer
            )

    assert isinstance(excinfo.value, LLMError)
    result = excinfo.value.result
    assert result.usage == LLMUsage(100, 80, 20)
    # (80 cache-hit * 0.003 + 20 miss * 0.15 + 20 output * 0.60) / 1M
    assert result.cost_usd == Decimal("0.000015")
    assert result.model == "deepseek-flash"
    assert result.provider_model == "deepseek-flash-1017"
    assert result.request_id == "req-invalid-schema"


@pytest.mark.asyncio
@respx.mock
async def test_truncated_response_reports_the_output_limit_and_paid_usage():
    respx.post("https://api.deepseek.com/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "chat-truncated",
                "model": "deepseek-v4-pro",
                "choices": [
                    {
                        "message": {"content": '{"topic": "agent mem'},
                        "finish_reason": "length",
                    }
                ],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 3000,
                    "completion_tokens_details": {"reasoning_tokens": 2500},
                },
            },
        )
    )
    async with httpx.AsyncClient() as client:
        gateway = DeepSeekGateway(make_settings(), client=client)
        with pytest.raises(LLMValidationError) as excinfo:
            await gateway.complete_json(
                model="deepseek-v4-pro",
                system="s",
                user="u",
                response_model=Answer,
            )

    assert "truncated" in str(excinfo.value)
    assert excinfo.value.result.usage.output_tokens == 3000
    assert excinfo.value.result.usage.thinking_tokens == 2500


@pytest.mark.asyncio
@respx.mock
async def test_empty_response_carries_paid_usage_for_accounting():
    respx.post("https://api.deepseek.com/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "chat-empty",
                "model": "deepseek-v4-pro",
                "choices": [
                    {"message": {"content": ""}, "finish_reason": "length"}
                ],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 3000,
                    "completion_tokens_details": {"reasoning_tokens": 3000},
                },
            },
        )
    )
    async with httpx.AsyncClient() as client:
        gateway = DeepSeekGateway(make_settings(), client=client)
        with pytest.raises(LLMValidationError) as excinfo:
            await gateway.complete_json(
                model="deepseek-v4-pro",
                system="s",
                user="u",
                response_model=Answer,
            )

    assert "empty content" in str(excinfo.value)
    assert "length" in str(excinfo.value)
    assert excinfo.value.result.usage.output_tokens == 3000
    assert excinfo.value.result.usage.thinking_tokens == 3000


@pytest.mark.asyncio
@respx.mock
async def test_gateway_cost_matches_usage_and_off_peak_prices(monkeypatch):
    monkeypatch.setattr(
        "researchflow.llm.gateway.utcnow",
        lambda: datetime(2026, 10, 25, 12, 0, tzinfo=UTC),
    )
    respx.post("https://api.deepseek.com/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "chat-3",
                "model": "deepseek-flash",
                "choices": [{"message": {"content": '{"answer":"ok"}'}}],
                "usage": {
                    "prompt_tokens": 100,
                    "prompt_cache_hit_tokens": 80,
                    "completion_tokens": 20,
                    "completion_tokens_details": {"reasoning_tokens": 7},
                },
            },
        )
    )
    async with httpx.AsyncClient() as client:
        gateway = DeepSeekGateway(make_settings(), client=client)
        result = await gateway.complete_json(
            model="deepseek-flash", system="s", user="u", response_model=Answer
        )

    assert result.usage.thinking_tokens == 7
    # (80 cache-hit * 0.003 + 20 miss * 0.15 + 20 output * 0.60) / 1M
    assert result.cost_usd == Decimal("0.000015")


@pytest.mark.asyncio
@respx.mock
async def test_transport_timeout_is_retried_then_succeeds():
    sleeps = NoSleep()
    route = respx.post("https://api.deepseek.com/chat/completions").mock(
        side_effect=[httpx.ReadTimeout("timed out"), success_response()]
    )
    async with httpx.AsyncClient() as client:
        gateway = DeepSeekGateway(make_settings(), client=client, sleep=sleeps)
        result = await gateway.complete_json(
            model="deepseek-flash", system="s", user="u", response_model=Answer
        )

    assert route.call_count == 2
    assert sleeps.calls == [1.0]
    assert result.content.answer == "ok"


@pytest.mark.asyncio
@respx.mock
async def test_repeated_5xx_exhausts_retries_and_carries_status():
    sleeps = NoSleep()
    route = respx.post("https://api.deepseek.com/chat/completions").mock(
        return_value=httpx.Response(503, text="upstream unavailable")
    )
    async with httpx.AsyncClient() as client:
        gateway = DeepSeekGateway(make_settings(), client=client, sleep=sleeps)
        with pytest.raises(LLMError) as excinfo:
            await gateway.complete_json(
                model="deepseek-flash", system="s", user="u", response_model=Answer
            )

    assert route.call_count == 3
    assert sleeps.calls == [1.0, 2.0]
    assert excinfo.value.status_code == 503
    assert "503" in str(excinfo.value)


@pytest.mark.asyncio
@respx.mock
async def test_transport_errors_exhaust_retries():
    sleeps = NoSleep()
    route = respx.post("https://api.deepseek.com/chat/completions").mock(
        side_effect=httpx.ConnectError("connection refused")
    )
    async with httpx.AsyncClient() as client:
        gateway = DeepSeekGateway(make_settings(), client=client, sleep=sleeps)
        with pytest.raises(LLMError, match="transport error"):
            await gateway.complete_json(
                model="deepseek-flash", system="s", user="u", response_model=Answer
            )

    assert route.call_count == 3
    assert sleeps.calls == [1.0, 2.0]


@pytest.mark.asyncio
@respx.mock
async def test_http_error_is_not_retried_and_does_not_leak_api_key():
    route = respx.post("https://api.deepseek.com/chat/completions").mock(
        return_value=httpx.Response(401, json={"error": {"message": "invalid key"}})
    )
    settings = make_settings(deepseek_api_key="super-secret-key")
    async with httpx.AsyncClient() as client:
        gateway = DeepSeekGateway(settings, client=client)
        with pytest.raises(LLMError) as excinfo:
            await gateway.complete_json(
                model="deepseek-flash", system="s", user="u", response_model=Answer
            )

    assert route.call_count == 1
    assert excinfo.value.status_code == 401
    assert "super-secret-key" not in str(excinfo.value)


@pytest.mark.asyncio
@respx.mock
async def test_empty_api_key_fails_without_a_request():
    route = respx.post("https://api.deepseek.com/chat/completions").mock(
        return_value=success_response()
    )
    settings = make_settings(deepseek_api_key="")
    async with httpx.AsyncClient() as client:
        gateway = DeepSeekGateway(settings, client=client)
        with pytest.raises(LLMError, match="DEEPSEEK_API_KEY is empty"):
            await gateway.complete_json(
                model="deepseek-flash", system="s", user="u", response_model=Answer
            )

    assert not route.called


@pytest.mark.asyncio
@respx.mock
async def test_unknown_model_is_rejected_before_a_request():
    route = respx.post("https://api.deepseek.com/chat/completions").mock(
        return_value=success_response()
    )
    async with httpx.AsyncClient() as client:
        gateway = DeepSeekGateway(make_settings(), client=client)
        with pytest.raises(ValueError, match="unsupported DeepSeek model"):
            await gateway.complete_json(
                model="gpt-4-flash", system="s", user="u", response_model=Answer
            )

    assert not route.called


@pytest.mark.asyncio
@respx.mock
async def test_request_enforces_schema_and_thinking_flag():
    route = respx.post("https://api.deepseek.com/chat/completions").mock(
        return_value=success_response()
    )
    async with httpx.AsyncClient() as client:
        gateway = DeepSeekGateway(make_settings(), client=client)
        await gateway.complete_json(
            model="deepseek-flash",
            system="system prompt",
            user="user prompt",
            response_model=Answer,
            thinking=True,
            temperature=0.2,
            max_tokens=123,
        )

    request = route.calls.last.request
    payload = json.loads(request.content)
    assert request.headers["authorization"] == "Bearer test-key"
    assert payload["model"] == "deepseek-flash"
    assert payload["response_format"] == {"type": "json_object"}
    assert payload["thinking"] == {"type": "enabled"}
    assert payload["temperature"] == 0.2
    assert payload["max_tokens"] == 123
    assert "JSON Schema" in payload["messages"][1]["content"]
    assert '"answer"' in payload["messages"][1]["content"]


@pytest.mark.asyncio
@respx.mock
async def test_request_explicitly_disables_thinking_when_flag_is_false():
    route = respx.post("https://api.deepseek.com/chat/completions").mock(
        return_value=success_response()
    )
    async with httpx.AsyncClient() as client:
        gateway = DeepSeekGateway(make_settings(), client=client)
        await gateway.complete_json(
            model="deepseek-flash",
            system="system prompt",
            user="user prompt",
            response_model=Answer,
            thinking=False,
        )

    payload = json.loads(route.calls.last.request.content)
    assert payload["thinking"] == {"type": "disabled"}


@pytest.mark.asyncio
async def test_default_client_uses_configured_timeout():
    gateway = DeepSeekGateway(make_settings(request_timeout_s=7.5))
    try:
        assert gateway.client.timeout == httpx.Timeout(7.5)
    finally:
        await gateway.client.aclose()


@pytest.mark.asyncio
async def test_record_model_call_persists_usage(db_session):
    result = LLMResult(
        content=Answer(answer="ok"),
        model="deepseek-flash",
        provider_model="deepseek-flash-1017",
        usage=LLMUsage(
            input_tokens=100,
            cached_input_tokens=80,
            output_tokens=20,
            thinking_tokens=5,
        ),
        cost_usd=Decimal("0.000123"),
        request_id="req-1",
        input_hash="a" * 64,
    )

    call = await record_model_call(
        db_session,
        result,
        watch_id=None,
        run_id=None,
        stage="screening",
        agent="screen",
        prompt_version="screen.v1",
    )
    await db_session.commit()

    stored = (
        await db_session.execute(select(ModelCall).where(ModelCall.id == call.id))
    ).scalar_one()
    assert stored.stage == "screening"
    assert stored.agent == "screen"
    assert stored.model == "deepseek-flash"
    assert stored.provider_model == "deepseek-flash-1017"
    assert stored.input_tokens == 100
    assert stored.cached_input_tokens == 80
    assert stored.output_tokens == 20
    assert stored.thinking_tokens == 5
    assert stored.cost_usd == Decimal("0.000123")
    assert stored.request_id == "req-1"
    assert stored.prompt_version == "screen.v1"
    assert stored.input_hash == "a" * 64
