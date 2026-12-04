"""Request/response models for the public AI API (contract §5, §6, §8)."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Status = Literal["answered", "not_found", "refused", "blocked", "escalated"]


class Overrides(BaseModel):
    """Experiment overrides; honoured for ADMIN callers only (contract §8)."""
    model_config = ConfigDict(extra="forbid")

    prompt_version: str | None = Field(default=None, pattern=r"^v\d+$")
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    top_p: float | None = Field(default=None, gt=0.0, le=1.0)
    max_output_tokens: int | None = Field(default=None, ge=1, le=16000)
    top_k: int | None = Field(default=None, ge=1, le=50)
    similarity_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    collection: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    use_rag: bool | None = None
    reasoning_effort: Literal["none", "minimal", "low", "medium", "high"] | None = None


class ChatRequest(BaseModel):
    # No max_length here on purpose: an over-long question gets 400 INPUT_TOO_LONG (with the limit)
    # instead of a generic 422, and is still audited. A hard cap protects against abuse.
    question: str = Field(min_length=1, max_length=100_000)
    account_number: str | None = Field(default=None, pattern=r"^[Kk][Bb]\d{8}$")
    overrides: Overrides | None = None


class ExplainRequest(BaseModel):
    account_number: str | None = Field(default=None, pattern=r"^[Kk][Bb]\d{8}$")
    limit: int = Field(default=3, ge=1, le=20)


class IngestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    force: bool = False
    names: list[str] | None = Field(default=None, max_length=500)
    chunk_size: int | None = Field(default=None, ge=50, le=8000)
    chunk_overlap: int | None = Field(default=None, ge=0, le=4000)
    collection: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")


class SourceOut(BaseModel):
    document: str
    page: int
    chunk_id: str
    score: float


class EscalationOut(BaseModel):
    escalation_id: str
    message: str


class ToolCallOut(BaseModel):
    name: str
    arguments: dict
    authorized: bool
    rows: int
    error: str | None = None


class GuardrailsOut(BaseModel):
    pii_masked: list[str]
    injection_detected: bool
    scope: str
    outcome: str


class UsageOut(BaseModel):
    prompt_tokens: int
    completion_tokens: int
    reasoning_tokens: int
    total_tokens: int
    embedding_tokens: int
    estimated_cost_usd: float
    llm_calls: int


class AIResponse(BaseModel):
    status: Status
    answer: str
    sources: list[SourceOut]
    confidence: float | None
    disclaimer: str
    escalation: EscalationOut | None
    tool_calls: list[ToolCallOut]
    guardrails: GuardrailsOut
    usage: UsageOut
    prompt_version: str | None
    model: str | None
    correlation_id: str
    latency_ms: int
