"""Error-handling tests for the Azure OpenAI client: retry/back-off, Retry-After, content filter, usage, cost."""
import logging

import pytest

from app.llm.client import ContentFilteredError, GenerationParams, LLMClient, LLMError
from app.llm.usage import Pricing, UsageLedger
from tests.conftest import (FakeOpenAI, auth_error, chat_response, content_filter_error, make_settings,
                            rate_limit_error, server_error, timeout_error)

PRICING = Pricing(chat_input_per_1m=1.25, chat_output_per_1m=10.0, embedding_per_1m=0.13)
PARAMS = GenerationParams(temperature=0.2, top_p=0.9, max_output_tokens=300, reasoning_effort="none")
MESSAGES = [{"role": "user", "content": "hi"}]


def make_client(fake, sleeps, **settings):
    return LLMClient(make_settings(**settings), PRICING, sdk_client=fake, sleep=sleeps.append, rand=lambda: 0.0)


def test_successful_call_records_usage_and_cost(caplog):
    fake, sleeps = FakeOpenAI().script(chat_response("ok", prompt_tokens=1000, completion_tokens=200,
                                                     reasoning_tokens=50)), []
    ledger = UsageLedger()
    with caplog.at_level(logging.INFO, logger="llm"):
        result = make_client(fake, sleeps).chat(MESSAGES, params=PARAMS, task="rag_answer", ledger=ledger)
    assert result.content == "ok" and result.attempts == 1
    assert (ledger.prompt_tokens, ledger.completion_tokens, ledger.reasoning_tokens, ledger.total_tokens) == (1000, 200, 50, 1200)
    expected = (1000 * 1.25 + 200 * 10.0) / 1_000_000
    assert result.cost_usd == pytest.approx(expected) and ledger.estimated_cost_usd == pytest.approx(expected)
    record = next(r for r in caplog.records if r.getMessage() == "llm call completed")
    assert record.fields["prompt_tokens"] == 1000 and record.fields["reasoning_tokens"] == 50
    assert record.fields["estimated_cost_usd"] == pytest.approx(expected)


def test_request_uses_deployment_reasoning_effort_and_max_completion_tokens():
    fake = FakeOpenAI().script(chat_response("ok"))
    make_client(fake, []).chat(MESSAGES, params=PARAMS, task="t", response_format={"type": "json_object"})
    kwargs = fake.chat_calls[0]
    assert kwargs["model"] == "gpt-6.1-terra" and kwargs["reasoning_effort"] == "none"
    assert kwargs["max_completion_tokens"] == 300 and "max_tokens" not in kwargs
    assert kwargs["temperature"] == 0.2 and kwargs["top_p"] == 0.9
    assert kwargs["response_format"] == {"type": "json_object"}


def test_sampling_params_dropped_when_reasoning_enabled():
    fake = FakeOpenAI().script(chat_response("ok"))
    params = GenerationParams(temperature=0.2, top_p=0.9, max_output_tokens=300, reasoning_effort="low")
    make_client(fake, []).chat(MESSAGES, params=params, task="t")
    kwargs = fake.chat_calls[0]
    assert kwargs["reasoning_effort"] == "low" and "temperature" not in kwargs and "top_p" not in kwargs


def test_retries_429_honouring_retry_after():
    fake, sleeps = FakeOpenAI().script(rate_limit_error("2"), rate_limit_error("7"), chat_response("ok")), []
    result = make_client(fake, sleeps).chat(MESSAGES, params=PARAMS, task="t")
    assert result.content == "ok" and result.attempts == 3
    assert sleeps == [2.0, 7.0]


def test_retry_after_is_capped():
    fake, sleeps = FakeOpenAI().script(rate_limit_error("600"), chat_response("ok")), []
    make_client(fake, sleeps, llm_retry_after_max_seconds=30.0).chat(MESSAGES, params=PARAMS, task="t")
    assert sleeps == [30.0]


def test_429_without_retry_after_uses_exponential_backoff():
    fake, sleeps = FakeOpenAI().script(rate_limit_error(None), rate_limit_error(None), chat_response("ok")), []
    make_client(fake, sleeps).chat(MESSAGES, params=PARAMS, task="t")
    assert sleeps == [0.5, 1.0]


def test_timeout_retried_with_exponential_backoff():
    fake, sleeps = FakeOpenAI().script(timeout_error(), timeout_error(), timeout_error(), chat_response("ok")), []
    result = make_client(fake, sleeps).chat(MESSAGES, params=PARAMS, task="t")
    assert result.attempts == 4 and sleeps == [0.5, 1.0, 2.0]


def test_timeouts_exhaust_retries():
    fake, sleeps = FakeOpenAI().script(*[timeout_error() for _ in range(4)]), []
    with pytest.raises(LLMError) as exc:
        make_client(fake, sleeps).chat(MESSAGES, params=PARAMS, task="t")
    assert exc.value.code == "LLM_TIMEOUT" and exc.value.status_code == 504 and exc.value.attempts == 4
    assert len(fake.chat_calls) == 4 and len(sleeps) == 3


def test_persistent_429_maps_to_llm_rate_limited():
    fake = FakeOpenAI().script(*[rate_limit_error("1") for _ in range(4)])
    with pytest.raises(LLMError) as exc:
        make_client(fake, []).chat(MESSAGES, params=PARAMS, task="t")
    assert exc.value.code == "LLM_RATE_LIMITED" and exc.value.status_code == 503


def test_server_error_retried():
    fake, sleeps = FakeOpenAI().script(server_error(503), chat_response("ok")), []
    assert make_client(fake, sleeps).chat(MESSAGES, params=PARAMS, task="t").content == "ok"
    assert len(sleeps) == 1


def test_content_filter_400_is_not_retried():
    fake, sleeps = FakeOpenAI().script(content_filter_error(), chat_response("never")), []
    with pytest.raises(ContentFilteredError):
        make_client(fake, sleeps).chat(MESSAGES, params=PARAMS, task="t")
    assert len(fake.chat_calls) == 1 and sleeps == []


def test_content_filter_finish_reason_raises_but_counts_usage():
    fake = FakeOpenAI().script(chat_response(None, finish_reason="content_filter", prompt_tokens=50, completion_tokens=0))
    ledger = UsageLedger()
    with pytest.raises(ContentFilteredError):
        make_client(fake, []).chat(MESSAGES, params=PARAMS, task="t", ledger=ledger)
    assert ledger.prompt_tokens == 50 and ledger.llm_calls == 1


def test_non_retryable_client_error():
    fake, sleeps = FakeOpenAI().script(auth_error()), []
    with pytest.raises(LLMError) as exc:
        make_client(fake, sleeps).chat(MESSAGES, params=PARAMS, task="t")
    assert exc.value.code == "LLM_REQUEST_REJECTED" and sleeps == []


def test_tool_calls_are_parsed():
    fake = FakeOpenAI().script(chat_response(tool_calls=[{"id": "c1", "name": "get_recent_transactions",
                                                          "arguments": {"limit": 3}}]))
    result = make_client(fake, []).chat(MESSAGES, params=PARAMS, task="t", tools=[{"type": "function"}],
                                        tool_choice="auto")
    assert result.tool_calls[0].name == "get_recent_transactions"
    assert result.tool_calls[0].parsed_arguments() == {"limit": 3}
    assert result.assistant_message()["tool_calls"][0]["id"] == "c1"


def test_embeddings_batched_with_usage_and_dimension_check():
    fake = FakeOpenAI()
    ledger = UsageLedger()
    client = make_client(fake, [])
    result = client.embed([f"text number {i}" for i in range(5)], purpose="test", ledger=ledger, batch_size=2)
    assert len(result.vectors) == 5 and len(fake.embed_calls) == 3
    assert result.tokens == 15 and ledger.embedding_tokens == 15
    assert ledger.estimated_cost_usd == pytest.approx(15 * 0.13 / 1_000_000)

    bad = LLMClient(make_settings(embedding_dimensions=3072), PRICING, sdk_client=fake, sleep=lambda s: None)
    with pytest.raises(LLMError) as exc:
        bad.embed(["x"], purpose="test")
    assert exc.value.code == "EMBEDDING_DIMENSION_MISMATCH"


def test_embedding_retry_on_429():
    fake, sleeps = FakeOpenAI(), []
    fake.embed_errors = [rate_limit_error("3")]
    make_client(fake, sleeps).embed(["hello"], purpose="query")
    assert sleeps == [3.0]


def test_v1_endpoint_builds_openai_client_and_classic_builds_azure():
    import openai

    v1 = LLMClient(make_settings(azure_endpoint="https://r.openai.azure.com/openai/v1/"), PRICING).sdk
    assert type(v1) is openai.OpenAI and v1.max_retries == 0
    classic = LLMClient(make_settings(azure_endpoint="https://r.openai.azure.com", azure_api_version="2024-10-21"),
                        PRICING).sdk
    assert isinstance(classic, openai.AzureOpenAI) and classic.max_retries == 0


def test_missing_configuration_raises_llm_not_configured():
    client = LLMClient(make_settings(azure_endpoint="", azure_api_key=""), PRICING)
    assert not client.configured
    with pytest.raises(LLMError) as exc:
        client.chat(MESSAGES, params=PARAMS, task="t")
    assert exc.value.code == "LLM_NOT_CONFIGURED"
