import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol, TypeVar

import httpx
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from researchflow.config import Settings
from researchflow.models import ModelCall, utcnow

T = TypeVar("T", bound=BaseModel)
Sleep = Callable[[float], Awaitable[None]]


class LLMError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class LLMUsage:
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    thinking_tokens: int = 0


@dataclass(frozen=True)
class LLMResult:
    content: BaseModel
    model: str
    provider_model: str
    usage: LLMUsage
    cost_usd: Decimal
    request_id: str | None
    input_hash: str


class LLMValidationError(LLMError):
    """A paid model response whose content does not match the response model."""

    def __init__(self, message: str, result: LLMResult) -> None:
        super().__init__(message)
        self.result = result


class _UnparsedContent(BaseModel):
    raw_text: str


class JsonGateway(Protocol):
    async def complete_json(
        self,
        *,
        model: str,
        system: str,
        user: str,
        response_model: type[T],
        thinking: bool = False,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> LLMResult: ...


# USD per 1M tokens: (cache hit, cache miss, output), off-peak then peak.
PRICES: dict[str, tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]] = {
    "deepseek-flash": (
        Decimal("0.003"),
        Decimal("0.15"),
        Decimal("0.60"),
        Decimal("0.006"),
        Decimal("0.30"),
        Decimal("1.20"),
    ),
    "deepseek-v4-pro": (
        Decimal("0.022"),
        Decimal("0.66"),
        Decimal("1.98"),
        Decimal("0.044"),
        Decimal("1.32"),
        Decimal("3.96"),
    ),
}


def is_peak(at: datetime) -> bool:
    utc = at.astimezone(UTC)
    if utc.weekday() >= 5:
        return False
    hour = utc.hour
    return 1 <= hour < 4 or 6 <= hour < 10


def _model_family(model: str) -> str:
    if model in PRICES:
        return model
    raise ValueError(f"unsupported DeepSeek model: {model}")


def calculate_cost_usd(model: str, usage: LLMUsage, at: datetime) -> Decimal:
    hit, miss, output, peak_hit, peak_miss, peak_output = PRICES[_model_family(model)]
    if is_peak(at):
        hit, miss, output = peak_hit, peak_miss, peak_output
    cached = min(usage.cached_input_tokens, usage.input_tokens)
    uncached = usage.input_tokens - cached
    total = (
        Decimal(cached) * hit + Decimal(uncached) * miss + Decimal(usage.output_tokens) * output
    ) / Decimal(1_000_000)
    return total.quantize(Decimal("0.000001"))


class DeepSeekGateway:
    def __init__(
        self,
        settings: Settings,
        *,
        client: httpx.AsyncClient | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.settings = settings
        self.client = client or httpx.AsyncClient(timeout=settings.request_timeout_s)
        self.sleep = sleep

    async def complete_json(
        self,
        *,
        model: str,
        system: str,
        user: str,
        response_model: type[T],
        thinking: bool = False,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> LLMResult:
        _model_family(model)
        api_key = self.settings.deepseek_api_key.get_secret_value()
        if not api_key:
            raise LLMError("DEEPSEEK_API_KEY is empty")

        schema = json.dumps(response_model.model_json_schema(), ensure_ascii=False)
        full_user = (
            f"{user}\n\n必须严格按以下 JSON Schema 输出，不要输出 Markdown 代码块：\n{schema}"
        )
        payload: dict = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": full_user},
            ],
            "response_format": {"type": "json_object"},
            "temperature": temperature,
            "max_tokens": max_tokens,
            "thinking": {"type": "enabled" if thinking else "disabled"},
        }

        endpoint = f"{self.settings.deepseek_base_url.rstrip('/')}/chat/completions"
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        response: httpx.Response | None = None

        for attempt in range(3):
            try:
                response = await self.client.post(endpoint, headers=headers, json=payload)
            except httpx.TransportError as exc:
                if attempt == 2:
                    raise LLMError(f"transport error: {exc}") from exc
                await self.sleep(min(2**attempt, 8))
                continue
            if response.status_code == 429 or response.status_code >= 500:
                if attempt < 2:
                    await self.sleep(min(2**attempt, 8))
                    continue
            if response.status_code >= 400:
                raise LLMError(
                    f"DeepSeek HTTP {response.status_code}: {response.text[:500]}",
                    status_code=response.status_code,
                )
            break

        if response is None:
            raise LLMError("no response from DeepSeek")

        try:
            data = response.json()
        except ValueError as exc:
            raise LLMError("DeepSeek response is not valid JSON") from exc
        if not isinstance(data, dict):
            raise LLMError("DeepSeek response is not a JSON object")
        try:
            choice = data["choices"][0]
            content_text = choice["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError("DeepSeek response has no message content") from exc
        finish_reason = (
            choice.get("finish_reason") if isinstance(choice, dict) else None
        )

        usage_data = data.get("usage") or {}
        input_tokens = int(usage_data.get("prompt_tokens", 0))
        cached = int(usage_data.get("prompt_cache_hit_tokens", 0))
        output_tokens = int(usage_data.get("completion_tokens", 0))
        details = usage_data.get("completion_tokens_details") or {}
        thinking_tokens = int(details.get("reasoning_tokens", 0))
        usage = LLMUsage(input_tokens, cached, output_tokens, thinking_tokens)
        at = utcnow()
        cost = calculate_cost_usd(model, usage, at)
        provider_model = str(data.get("model") or model)
        request_id = response.headers.get("x-request-id") or data.get("id")
        input_hash = hashlib.sha256(f"{model}\n{system}\n{user}".encode()).hexdigest()

        if not isinstance(content_text, str) or not content_text:
            result = LLMResult(
                content=_UnparsedContent(
                    raw_text=content_text if isinstance(content_text, str) else ""
                ),
                model=model,
                provider_model=provider_model,
                usage=usage,
                cost_usd=cost,
                request_id=request_id,
                input_hash=input_hash,
            )
            suffix = (
                " (finish_reason=length: output token limit reached)"
                if finish_reason == "length"
                else ""
            )
            raise LLMValidationError(
                f"DeepSeek returned empty content{suffix}", result
            )

        try:
            parsed = response_model.model_validate_json(content_text)
        except (ValidationError, ValueError) as exc:
            result = LLMResult(
                content=_UnparsedContent(raw_text=content_text),
                model=model,
                provider_model=provider_model,
                usage=usage,
                cost_usd=cost,
                request_id=request_id,
                input_hash=input_hash,
            )
            prefix = (
                "DeepSeek output was truncated at the token limit; "
                if finish_reason == "length"
                else ""
            )
            raise LLMValidationError(
                f"{prefix}invalid JSON for {response_model.__name__}: {exc}",
                result,
            ) from exc

        return LLMResult(
            content=parsed,
            model=model,
            provider_model=provider_model,
            usage=usage,
            cost_usd=cost,
            request_id=request_id,
            input_hash=input_hash,
        )


async def record_model_call(
    session: AsyncSession,
    result: LLMResult,
    *,
    watch_id,
    run_id,
    stage: str,
    agent: str,
    prompt_version: str,
) -> ModelCall:
    call = ModelCall(
        watch_id=watch_id,
        run_id=run_id,
        stage=stage,
        agent=agent,
        model=result.model,
        provider_model=result.provider_model,
        input_tokens=result.usage.input_tokens,
        cached_input_tokens=result.usage.cached_input_tokens,
        output_tokens=result.usage.output_tokens,
        thinking_tokens=result.usage.thinking_tokens,
        cost_usd=result.cost_usd,
        request_id=result.request_id,
        prompt_version=prompt_version,
        input_hash=result.input_hash,
    )
    session.add(call)
    await session.flush()
    return call
