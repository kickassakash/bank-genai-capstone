"""Azure OpenAI client: chat completions + embeddings with visible retry/back-off, usage and cost logging.

* v1 endpoint (``.../openai/v1``) -> ``openai.OpenAI(base_url=..., api_key=...)``; otherwise
  ``openai.AzureOpenAI(azure_endpoint=..., api_version=...)``.
* The SDK's own retries are disabled (``max_retries=0``); this module retries instead so that the
  behaviour is explicit, logged and unit-tested:
    - 429            -> wait ``Retry-After`` / ``retry-after-ms`` (capped), else exponential back-off
    - timeouts, connection errors, 408/409/5xx -> exponential back-off with jitter
    - content filter (HTTP 400 ``content_filter`` or ``finish_reason == "content_filter"``)
                     -> NO retry, raises ``ContentFilteredError``
    - other 4xx      -> no retry, ``LLMError(LLM_REQUEST_REJECTED)``
* Every call logs prompt / completion / reasoning / total tokens (from the API ``usage`` field),
  latency, attempts and the estimated cost.
"""
from __future__ import annotations

import json
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import openai

from app.common.logging import log_fields
from app.config import Settings
from app.llm.usage import ChatUsage, Pricing, UsageLedger

log = logging.getLogger("llm")

RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504}


class LLMError(Exception):
    """A model call failed. ``code``/``status_code`` map onto the API error envelope."""

    def __init__(self, code: str, message: str, status_code: int = 503, attempts: int = 1):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.attempts = attempts


class ContentFilteredError(LLMError):
    def __init__(self, message: str = "The request or response was blocked by the content filter.",
                 attempts: int = 1):
        super().__init__("CONTENT_FILTERED", message, status_code=200, attempts=attempts)


@dataclass(frozen=True)
class GenerationParams:
    temperature: float | None = None
    top_p: float | None = None
    max_output_tokens: int = 500
    reasoning_effort: str | None = "none"

    def as_dict(self) -> dict:
        return {"temperature": self.temperature, "top_p": self.top_p,
                "max_output_tokens": self.max_output_tokens, "reasoning_effort": self.reasoning_effort}


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str

    def parsed_arguments(self) -> dict:
        try:
            value = json.loads(self.arguments or "{}")
            return value if isinstance(value, dict) else {}
        except ValueError:
            return {}


@dataclass
class ChatResult:
    content: str | None
    finish_reason: str | None
    usage: ChatUsage
    cost_usd: float
    latency_ms: int
    attempts: int
    model: str
    tool_calls: list[ToolCall] = field(default_factory=list)

    def assistant_message(self) -> dict:
        """The assistant turn to append to the conversation before sending tool results back."""
        msg: dict[str, Any] = {"role": "assistant", "content": self.content or ""}
        if self.tool_calls:
            msg["tool_calls"] = [{"id": tc.id, "type": "function",
                                  "function": {"name": tc.name, "arguments": tc.arguments}}
                                 for tc in self.tool_calls]
        return msg


@dataclass
class EmbeddingResult:
    vectors: list[list[float]]
    tokens: int
    cost_usd: float


def _is_content_filter_error(exc: openai.APIStatusError) -> bool:
    if exc.status_code != 400:
        return False
    if (exc.code or "") == "content_filter":
        return True
    body = exc.body if isinstance(exc.body, dict) else {}
    inner = body.get("innererror") or {}
    return (inner.get("code") == "ResponsibleAIPolicyViolation" or "content_filter_result" in inner
            or "content_filter" in str(body.get("code", "")))


def _retry_after_seconds(exc: openai.APIStatusError) -> float | None:
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    try:
        if headers.get("retry-after-ms"):
            return float(headers["retry-after-ms"]) / 1000.0
        if headers.get("retry-after"):
            return float(headers["retry-after"])
    except (TypeError, ValueError):
        return None  # HTTP-date form: fall back to exponential back-off
    return None


class LLMClient:
    def __init__(self, settings: Settings, pricing: Pricing, sdk_client: Any | None = None,
                 sleep: Callable[[float], None] = time.sleep, rand: Callable[[], float] = random.random):
        self.settings = settings
        self.pricing = pricing
        self._sdk = sdk_client
        self._sleep = sleep
        self._rand = rand

    # ------------------------------------------------------------------ SDK client
    @property
    def sdk(self):
        if self._sdk is None:
            self._sdk = self._build_sdk_client()
        return self._sdk

    def _build_sdk_client(self):
        s = self.settings
        if not s.azure_endpoint or not s.azure_api_key:
            raise LLMError("LLM_NOT_CONFIGURED", "Azure OpenAI endpoint/key are not configured", 503)
        endpoint = s.azure_endpoint.rstrip("/")
        if endpoint.endswith("/openai/v1"):
            return openai.OpenAI(base_url=endpoint + "/", api_key=s.azure_api_key,
                                 timeout=s.llm_timeout_seconds, max_retries=0)
        return openai.AzureOpenAI(azure_endpoint=endpoint, api_key=s.azure_api_key,
                                  api_version=s.azure_api_version or "2024-10-21",
                                  timeout=s.llm_timeout_seconds, max_retries=0)

    @property
    def configured(self) -> bool:
        return self._sdk is not None or bool(self.settings.azure_endpoint and self.settings.azure_api_key)

    # ------------------------------------------------------------------ retry core
    def _backoff(self, attempt: int) -> float:
        base = self.settings.llm_backoff_base_seconds * (2 ** (attempt - 1))
        delay = min(base, self.settings.llm_backoff_max_seconds)
        return delay + delay * 0.25 * self._rand()

    def _call_with_retry(self, operation: str, fn: Callable[[], Any]) -> tuple[Any, int]:
        max_attempts = max(1, self.settings.llm_max_retries + 1)
        for attempt in range(1, max_attempts + 1):
            try:
                return fn(), attempt
            except openai.APITimeoutError:
                kind, status, wait, final_code, final_status = "timeout", None, self._backoff(attempt), "LLM_TIMEOUT", 504
            except openai.APIConnectionError:
                kind, status, wait, final_code, final_status = "connection", None, self._backoff(attempt), "LLM_UNAVAILABLE", 503
            except openai.APIStatusError as exc:
                if _is_content_filter_error(exc):
                    log_fields(log, "llm content filter triggered", logging.WARNING, operation=operation,
                               attempt=attempt, status=exc.status_code)
                    raise ContentFilteredError(attempts=attempt) from exc
                if exc.status_code not in RETRYABLE_STATUS:
                    log_fields(log, "llm request rejected", logging.ERROR, operation=operation,
                               status=exc.status_code, error_code=exc.code, attempt=attempt)
                    raise LLMError("LLM_REQUEST_REJECTED",
                                   f"The language model rejected the request (HTTP {exc.status_code})", 502,
                                   attempt) from exc
                status = exc.status_code
                if status == 429:
                    retry_after = _retry_after_seconds(exc)
                    kind, final_code, final_status = "rate_limited", "LLM_RATE_LIMITED", 503
                    wait = (min(retry_after, self.settings.llm_retry_after_max_seconds)
                            if retry_after is not None else self._backoff(attempt))
                else:
                    kind, final_code, final_status = "server_error", "LLM_UNAVAILABLE", 503
                    wait = self._backoff(attempt)
            if attempt == max_attempts:
                log_fields(log, "llm call failed after retries", logging.ERROR, operation=operation,
                           attempts=attempt, error_type=kind, status=status)
                raise LLMError(final_code, f"The language model is unavailable ({kind}) after {attempt} attempt(s)",
                               final_status, attempt)
            log_fields(log, "llm call failed, retrying", logging.WARNING, operation=operation, attempt=attempt,
                       error_type=kind, status=status, wait_s=round(wait, 3))
            self._sleep(wait)
        raise AssertionError("unreachable")  # pragma: no cover

    # ------------------------------------------------------------------ chat
    def chat(self, messages: list[dict], *, params: GenerationParams, task: str,
             tools: list[dict] | None = None, tool_choice: str | None = None,
             response_format: dict | None = None, ledger: UsageLedger | None = None) -> ChatResult:
        kwargs: dict[str, Any] = {
            "model": self.settings.chat_deployment,
            "messages": messages,
            "max_completion_tokens": params.max_output_tokens,
        }
        effort = params.reasoning_effort
        if effort:
            kwargs["reasoning_effort"] = effort
        # Reasoning deployments only accept sampling parameters with reasoning_effort="none".
        sampling_allowed = not effort or effort == "none"
        if sampling_allowed and params.temperature is not None:
            kwargs["temperature"] = params.temperature
        if sampling_allowed and params.top_p is not None:
            kwargs["top_p"] = params.top_p
        if tools:
            kwargs["tools"] = tools
            if tool_choice:
                kwargs["tool_choice"] = tool_choice
        if response_format:
            kwargs["response_format"] = response_format

        started = time.perf_counter()
        response, attempts = self._call_with_retry(f"chat:{task}", lambda: self.sdk.chat.completions.create(**kwargs))
        latency_ms = int((time.perf_counter() - started) * 1000)

        usage = ChatUsage.from_api(getattr(response, "usage", None))
        cost = self.pricing.chat_cost(usage.prompt_tokens, usage.completion_tokens)
        if ledger is not None:
            ledger.add_chat(usage, cost, task)
        choice = response.choices[0] if getattr(response, "choices", None) else None
        finish_reason = getattr(choice, "finish_reason", None)
        message = getattr(choice, "message", None)
        tool_calls = [ToolCall(id=tc.id, name=tc.function.name, arguments=tc.function.arguments or "{}")
                      for tc in (getattr(message, "tool_calls", None) or [])]
        log_fields(log, "llm call completed", operation="chat", task=task, deployment=self.settings.chat_deployment,
                   prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens,
                   reasoning_tokens=usage.reasoning_tokens, total_tokens=usage.total_tokens,
                   cached_prompt_tokens=usage.cached_prompt_tokens, estimated_cost_usd=round(cost, 8),
                   latency_ms=latency_ms, attempts=attempts, finish_reason=finish_reason,
                   tool_calls=len(tool_calls), temperature=kwargs.get("temperature"), top_p=kwargs.get("top_p"),
                   max_output_tokens=params.max_output_tokens, reasoning_effort=effort)
        if finish_reason == "content_filter":
            raise ContentFilteredError("The model response was blocked by the content filter.", attempts)
        return ChatResult(content=getattr(message, "content", None), finish_reason=finish_reason, usage=usage,
                          cost_usd=cost, latency_ms=latency_ms, attempts=attempts,
                          model=getattr(response, "model", None) or self.settings.chat_deployment,
                          tool_calls=tool_calls)

    # ------------------------------------------------------------------ embeddings
    def embed(self, texts: list[str], *, purpose: str, ledger: UsageLedger | None = None,
              batch_size: int | None = None) -> EmbeddingResult:
        batch_size = max(1, batch_size or self.settings.embedding_batch_size)
        vectors: list[list[float]] = []
        tokens = 0
        started = time.perf_counter()
        for start in range(0, len(texts), batch_size):
            batch = texts[start:start + batch_size]
            response, _ = self._call_with_retry(
                f"embed:{purpose}",
                lambda b=batch: self.sdk.embeddings.create(model=self.settings.embedding_deployment, input=b))
            data = sorted(response.data, key=lambda d: d.index)
            for item in data:
                if len(item.embedding) != self.settings.embedding_dimensions:
                    raise LLMError("EMBEDDING_DIMENSION_MISMATCH",
                                   f"Embedding has {len(item.embedding)} dimensions, expected "
                                   f"{self.settings.embedding_dimensions}", 500)
                vectors.append(list(item.embedding))
            usage = getattr(response, "usage", None)
            tokens += int(getattr(usage, "total_tokens", 0) or getattr(usage, "prompt_tokens", 0) or 0)
        cost = self.pricing.embedding_cost(tokens)
        if ledger is not None:
            ledger.add_embedding(tokens, cost)
        log_fields(log, "embedding call completed", operation="embed", purpose=purpose,
                   deployment=self.settings.embedding_deployment, inputs=len(texts), embedding_tokens=tokens,
                   estimated_cost_usd=round(cost, 8), latency_ms=int((time.perf_counter() - started) * 1000))
        return EmbeddingResult(vectors=vectors, tokens=tokens, cost_usd=cost)
