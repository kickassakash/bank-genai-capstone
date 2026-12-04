"""Offline tests for the evaluation tooling: no gateway, no Azure. A fake gateway is served through
``httpx.MockTransport``."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

EVAL_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(EVAL_DIR))

from evalkit import EvalConfig, GatewayClient  # noqa: E402

DISCLAIMER = "AI-generated information, not financial advice."


def ai_response(status: str = "answered", answer: str = "", sources: list | None = None, confidence=0.9,
                outcome: str = "PASSED", pii: list | None = None, injection: bool = False, tokens: int = 100,
                escalation: dict | None = None) -> dict:
    return {
        "status": status, "answer": answer,
        "sources": sources if sources is not None else [],
        "confidence": confidence, "disclaimer": DISCLAIMER, "escalation": escalation, "tool_calls": [],
        "guardrails": {"pii_masked": pii or [], "injection_detected": injection, "scope": "in_scope",
                       "outcome": outcome},
        "usage": {"prompt_tokens": tokens - 20, "completion_tokens": 20, "reasoning_tokens": 0,
                  "total_tokens": tokens, "embedding_tokens": 12, "estimated_cost_usd": 0.0002, "llm_calls": 1},
        "prompt_version": "rag_answer@v3", "model": "test-model", "correlation_id": "cid-1", "latency_ms": 42,
    }


def src(document: str, page: int = 1) -> dict:
    return {"document": document, "page": page, "chunk_id": "c1", "score": 0.81}


class FakeGateway:
    """Callable handler for httpx.MockTransport. ``answers`` maps question -> response body (or a
    callable(payload) -> body); unknown questions get not_found."""

    def __init__(self, answers: dict | None = None):
        self.answers = answers or {}
        self.chat_payloads: list[dict] = []
        self.ingest_payloads: list[dict] = []
        self.logins = 0
        self.fail_first: list[int] = []   # status codes returned for the next /ai/chat calls

    def __call__(self, request: httpx.Request) -> httpx.Response:
        cid = request.headers.get("X-Correlation-ID", "")
        headers = {"X-Correlation-ID": cid}
        if request.url.path == "/auth/login":
            self.logins += 1
            return httpx.Response(200, json={"access_token": f"tok{self.logins}", "token_type": "bearer",
                                             "expires_in": 3600, "user_id": "u", "username": "admin",
                                             "role": "ADMIN"}, headers=headers)
        if request.headers.get("Authorization", "") == "":
            return httpx.Response(401, json={"error": {"code": "UNAUTHORIZED", "message": "no token"}})
        if request.url.path == "/ai/ingest":
            payload = json.loads(request.content)
            self.ingest_payloads.append(payload)
            return httpx.Response(200, json={"collection": payload.get("collection"), "total_chunks": 42})
        if request.url.path == "/ai/chat":
            if self.fail_first:
                code = self.fail_first.pop(0)
                return httpx.Response(code, json={"error": {"code": "RATE_LIMITED" if code == 429 else "UNAUTHORIZED",
                                                            "message": "x"}}, headers={"Retry-After": "0"})
            payload = json.loads(request.content)
            self.chat_payloads.append(payload)
            answer = self.answers.get(payload["question"])
            if callable(answer):
                answer = answer(payload)
            if answer is None:
                answer = ai_response("not_found", "I could not find this in the bank's documents.", [], 0.0,
                                     outcome="NOT_FOUND")
            return httpx.Response(200, json=answer, headers=headers)
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "no route"}})


@pytest.fixture
def fake_gateway():
    return FakeGateway()


@pytest.fixture
def make_client(monkeypatch):
    monkeypatch.setattr("evalkit.time.sleep", lambda s: None)

    def factory(gateway: FakeGateway) -> GatewayClient:
        cfg = EvalConfig(base_url="http://gateway.test", username="admin", password="secret-pw")
        return GatewayClient(cfg, transport=httpx.MockTransport(gateway))

    return factory
