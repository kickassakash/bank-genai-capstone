"""Service configuration, read once from environment variables.

Generation parameters are resolved per task with this precedence (lowest -> highest):

    prompt template ``params``  <  global env (TEMPERATURE / TOP_P / MAX_OUTPUT_TOKENS)
    <  per-task env (e.g. EXPLAIN_TRANSACTIONS_MAX_OUTPUT_TOKENS)  <  admin request overrides

See ``app.prompts.resolve_params``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from app.common.config import env

GENERATION_PARAMS = ("temperature", "top_p", "max_output_tokens")
PROMPT_TASKS = ("rag_answer", "explain_transactions", "model_only", "scope_classifier")
DEFAULT_DISCLAIMER = (
    "AI-generated information, not financial advice. Please verify important details in the "
    "official Kestrel Bank documents or with a Kestrel Bank advisor."
)


def _default_prompts_dir() -> str:
    # Container: /app/prompts (read-only volume). Local dev: <repo>/prompts.
    container_dir = Path("/app/prompts")
    if container_dir.is_dir():
        return str(container_dir)
    return str(Path(__file__).resolve().parents[3] / "prompts")


def _task_env_overrides() -> dict[str, dict[str, float | int]]:
    """Per-task env overrides, e.g. RAG_ANSWER_TEMPERATURE=0.1, EXPLAIN_TRANSACTIONS_MAX_OUTPUT_TOKENS=700."""
    overrides: dict[str, dict[str, float | int]] = {}
    for task in PROMPT_TASKS:
        values: dict[str, float | int] = {}
        for param in GENERATION_PARAMS:
            cast = int if param == "max_output_tokens" else float
            value = env(f"{task.upper()}_{param.upper()}", None, cast)
            if value is not None:
                values[param] = value
        if values:
            overrides[task] = values
    return overrides


def _csv(value: str) -> tuple[str, ...]:
    return tuple(v.strip().lower() for v in value.split(",") if v.strip())


@dataclass(frozen=True)
class Settings:
    # --- infrastructure
    database_url: str = "sqlite://"
    qdrant_url: str = "http://qdrant:6333"
    qdrant_api_key: str | None = field(default=None, repr=False)
    prompts_dir: str = field(default_factory=_default_prompts_dir)
    rabbitmq_url: str | None = field(default=None, repr=False)
    document_service_url: str = "http://document-service:8000"
    account_service_url: str = "http://account-service:8000"
    transaction_service_url: str = "http://transaction-service:8000"

    # --- Azure OpenAI
    azure_endpoint: str = ""
    azure_api_key: str = field(default="", repr=False)
    azure_api_version: str = ""
    chat_deployment: str = "gpt-6.1-terra"
    reasoning_effort: str = "none"
    embedding_deployment: str = "text-embedding-3-large"
    embedding_dimensions: int = 3072
    llm_timeout_seconds: float = 30.0
    llm_max_retries: int = 3
    llm_backoff_base_seconds: float = 1.0
    llm_backoff_max_seconds: float = 20.0
    llm_retry_after_max_seconds: float = 30.0

    # --- RAG
    chunk_size_tokens: int = 600
    chunk_overlap_tokens: int = 80
    top_k: int = 4
    similarity_threshold: float = 0.75
    qdrant_collection: str = "bank_policies"
    embedding_batch_size: int = 64
    docx_words_per_page: int = 500

    # --- generation (global env defaults; None = not set, the template value applies)
    temperature: float | None = None
    top_p: float | None = None
    max_output_tokens: int | None = None
    task_param_overrides: dict = field(default_factory=dict)
    max_input_chars: int = 2000
    low_confidence_threshold: float = 0.5
    prompt_rag_version: str = "v3"
    prompt_explain_version: str = "v1"
    prompt_model_only_version: str = "v1"
    prompt_scope_version: str = "v1"
    structured_output_repair_attempts: int = 1

    # --- pricing (USD per 1M tokens)
    price_chat_input_per_1m: float = 1.25
    price_chat_output_per_1m: float = 10.0
    price_embedding_per_1m: float = 0.13

    # --- governance / guardrails
    rate_limit_per_minute: int = 10
    admin_rate_limit_per_minute: int = 300
    scope_llm_classifier: bool = False
    max_tool_rounds: int = 3
    disclaimer: str = DEFAULT_DISCLAIMER
    bank_email_domains: tuple[str, ...] = ("kestrelbank.com", "kestrel.bank", "kestrelbank.example")

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=env("DATABASE_URL", required=True),
            qdrant_url=env("QDRANT_URL", "http://qdrant:6333"),
            qdrant_api_key=env("QDRANT_API_KEY"),
            prompts_dir=env("PROMPTS_DIR", _default_prompts_dir()),
            rabbitmq_url=env("RABBITMQ_URL"),
            document_service_url=env("DOCUMENT_SERVICE_URL", "http://document-service:8000"),
            account_service_url=env("ACCOUNT_SERVICE_URL", "http://account-service:8000"),
            transaction_service_url=env("TRANSACTION_SERVICE_URL", "http://transaction-service:8000"),
            azure_endpoint=env("AZURE_OPENAI_ENDPOINT", ""),
            azure_api_key=env("AZURE_OPENAI_API_KEY", ""),
            azure_api_version=env("AZURE_OPENAI_API_VERSION", ""),
            chat_deployment=env("AZURE_OPENAI_CHAT_DEPLOYMENT", "gpt-6.1-terra"),
            reasoning_effort=env("AZURE_OPENAI_REASONING_EFFORT", "none"),
            embedding_deployment=env("AZURE_OPENAI_EMBEDDING_DEPLOYMENT", "text-embedding-3-large"),
            embedding_dimensions=env("AZURE_OPENAI_EMBEDDING_DIMENSIONS", 3072, int),
            llm_timeout_seconds=env("AZURE_OPENAI_TIMEOUT_SECONDS", 30.0, float),
            llm_max_retries=env("AZURE_OPENAI_MAX_RETRIES", 3, int),
            llm_backoff_base_seconds=env("AZURE_OPENAI_BACKOFF_BASE_SECONDS", 1.0, float),
            llm_backoff_max_seconds=env("AZURE_OPENAI_BACKOFF_MAX_SECONDS", 20.0, float),
            llm_retry_after_max_seconds=env("AZURE_OPENAI_RETRY_AFTER_MAX_SECONDS", 30.0, float),
            chunk_size_tokens=env("CHUNK_SIZE_TOKENS", 600, int),
            chunk_overlap_tokens=env("CHUNK_OVERLAP_TOKENS", 80, int),
            top_k=env("TOP_K", 4, int),
            similarity_threshold=env("SIMILARITY_THRESHOLD", 0.75, float),
            qdrant_collection=env("QDRANT_COLLECTION", "bank_policies"),
            embedding_batch_size=env("EMBEDDING_BATCH_SIZE", 64, int),
            docx_words_per_page=env("DOCX_WORDS_PER_PAGE", 500, int),
            temperature=env("TEMPERATURE", None, float),
            top_p=env("TOP_P", None, float),
            max_output_tokens=env("MAX_OUTPUT_TOKENS", None, int),
            task_param_overrides=_task_env_overrides(),
            max_input_chars=env("MAX_INPUT_CHARS", 2000, int),
            low_confidence_threshold=env("LOW_CONFIDENCE_THRESHOLD", 0.5, float),
            prompt_rag_version=env("PROMPT_RAG_VERSION", "v3"),
            prompt_explain_version=env("PROMPT_EXPLAIN_VERSION", "v1"),
            prompt_model_only_version=env("PROMPT_MODEL_ONLY_VERSION", "v1"),
            prompt_scope_version=env("PROMPT_SCOPE_VERSION", "v1"),
            structured_output_repair_attempts=env("STRUCTURED_OUTPUT_REPAIR_ATTEMPTS", 1, int),
            price_chat_input_per_1m=env("PRICE_CHAT_INPUT_PER_1M", 1.25, float),
            price_chat_output_per_1m=env("PRICE_CHAT_OUTPUT_PER_1M", 10.0, float),
            price_embedding_per_1m=env("PRICE_EMBEDDING_PER_1M", 0.13, float),
            rate_limit_per_minute=env("AI_RATE_LIMIT_PER_MINUTE", 10, int),
            admin_rate_limit_per_minute=env("AI_ADMIN_RATE_LIMIT_PER_MINUTE", 300, int),
            scope_llm_classifier=env("SCOPE_LLM_CLASSIFIER", False, bool),
            max_tool_rounds=env("AI_MAX_TOOL_ROUNDS", 3, int),
            disclaimer=env("AI_DISCLAIMER", DEFAULT_DISCLAIMER),
            bank_email_domains=_csv(env("BANK_EMAIL_DOMAINS", "kestrelbank.com,kestrel.bank,kestrelbank.example")),
        )

    def validate(self) -> None:
        """Fail fast on configuration that can never work (not on unreachable dependencies)."""
        if self.chunk_overlap_tokens >= self.chunk_size_tokens:
            raise RuntimeError("CHUNK_OVERLAP_TOKENS must be smaller than CHUNK_SIZE_TOKENS")
        if not 0.0 <= self.similarity_threshold <= 1.0:
            raise RuntimeError("SIMILARITY_THRESHOLD must be between 0 and 1")
        if self.max_input_chars < 1 or self.top_k < 1:
            raise RuntimeError("MAX_INPUT_CHARS and TOP_K must be positive")

    def public_view(self) -> dict:
        """Non-secret effective configuration for GET /ai/config (never includes keys or URLs with credentials)."""
        endpoint_host = self.azure_endpoint.split("//")[-1].split("/")[0] if self.azure_endpoint else ""
        return {
            "azure_openai": {
                "endpoint_host": endpoint_host,
                "api_style": "v1" if self.azure_endpoint.rstrip("/").endswith("/openai/v1") else "azure-classic",
                "chat_deployment": self.chat_deployment,
                "embedding_deployment": self.embedding_deployment,
                "embedding_dimensions": self.embedding_dimensions,
                "reasoning_effort": self.reasoning_effort,
                "timeout_seconds": self.llm_timeout_seconds,
                "max_retries": self.llm_max_retries,
                "backoff_base_seconds": self.llm_backoff_base_seconds,
            },
            "rag": {
                "collection": self.qdrant_collection,
                "chunk_size_tokens": self.chunk_size_tokens,
                "chunk_overlap_tokens": self.chunk_overlap_tokens,
                "top_k": self.top_k,
                "similarity_threshold": self.similarity_threshold,
                "embedding_batch_size": self.embedding_batch_size,
                "docx_words_per_page": self.docx_words_per_page,
            },
            "generation": {
                "global_env": {"temperature": self.temperature, "top_p": self.top_p,
                               "max_output_tokens": self.max_output_tokens},
                "per_task_env": self.task_param_overrides,
                "precedence": "template < global env < per-task env < admin overrides",
                "structured_output_repair_attempts": self.structured_output_repair_attempts,
            },
            "guardrails": {
                "max_input_chars": self.max_input_chars,
                "low_confidence_threshold": self.low_confidence_threshold,
                "scope_llm_classifier": self.scope_llm_classifier,
                "max_tool_rounds": self.max_tool_rounds,
                "disclaimer": self.disclaimer,
            },
            "rate_limits": {
                "per_minute": self.rate_limit_per_minute,
                "admin_per_minute": self.admin_rate_limit_per_minute,
            },
            "pricing_usd_per_1m_tokens": {
                "chat_input": self.price_chat_input_per_1m,
                "chat_output": self.price_chat_output_per_1m,
                "embedding": self.price_embedding_per_1m,
            },
        }
