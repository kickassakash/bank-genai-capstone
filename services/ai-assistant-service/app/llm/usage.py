"""Token usage accounting and cost estimation (prices from PRICE_* env vars, USD per 1M tokens)."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Pricing:
    chat_input_per_1m: float
    chat_output_per_1m: float
    embedding_per_1m: float

    def chat_cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        # Reasoning tokens are already included in completion_tokens (billed as output).
        return (prompt_tokens * self.chat_input_per_1m + completion_tokens * self.chat_output_per_1m) / 1_000_000

    def embedding_cost(self, tokens: int) -> float:
        return tokens * self.embedding_per_1m / 1_000_000


@dataclass(frozen=True)
class ChatUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    cached_prompt_tokens: int = 0

    @classmethod
    def from_api(cls, usage) -> "ChatUsage":
        """Read the SDK ``usage`` object defensively (fields may be missing on some deployments)."""
        if usage is None:
            return cls()
        details = getattr(usage, "completion_tokens_details", None)
        prompt_details = getattr(usage, "prompt_tokens_details", None)
        prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion = int(getattr(usage, "completion_tokens", 0) or 0)
        return cls(
            prompt_tokens=prompt,
            completion_tokens=completion,
            reasoning_tokens=int(getattr(details, "reasoning_tokens", 0) or 0) if details else 0,
            total_tokens=int(getattr(usage, "total_tokens", 0) or (prompt + completion)),
            cached_prompt_tokens=int(getattr(prompt_details, "cached_tokens", 0) or 0) if prompt_details else 0,
        )


@dataclass
class UsageLedger:
    """Accumulates usage across every model call made while serving one request."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    embedding_tokens: int = 0
    llm_calls: int = 0
    estimated_cost_usd: float = 0.0
    calls: list[dict] = field(default_factory=list)

    def add_chat(self, usage: ChatUsage, cost: float, task: str) -> None:
        self.prompt_tokens += usage.prompt_tokens
        self.completion_tokens += usage.completion_tokens
        self.reasoning_tokens += usage.reasoning_tokens
        self.total_tokens += usage.total_tokens
        self.llm_calls += 1
        self.estimated_cost_usd += cost
        self.calls.append({"kind": "chat", "task": task, "prompt_tokens": usage.prompt_tokens,
                           "completion_tokens": usage.completion_tokens, "reasoning_tokens": usage.reasoning_tokens})

    def add_embedding(self, tokens: int, cost: float) -> None:
        self.embedding_tokens += tokens
        self.estimated_cost_usd += cost
        self.calls.append({"kind": "embedding", "tokens": tokens})

    def as_response(self) -> dict:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "total_tokens": self.total_tokens,
            "embedding_tokens": self.embedding_tokens,
            "estimated_cost_usd": round(self.estimated_cost_usd, 8),
            "llm_calls": self.llm_calls,
        }
