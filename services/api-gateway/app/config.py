"""Gateway settings (read once from the environment)."""
from dataclasses import dataclass, field

from app.common.config import env

SERVICE_NAME = "api-gateway"

# Logical upstream name -> env var holding its base URL (and default for local runs).
UPSTREAM_ENV = {
    "auth-service": ("AUTH_SERVICE_URL", "http://auth-service:8000"),
    "customer-service": ("CUSTOMER_SERVICE_URL", "http://customer-service:8000"),
    "account-service": ("ACCOUNT_SERVICE_URL", "http://account-service:8000"),
    "transaction-service": ("TRANSACTION_SERVICE_URL", "http://transaction-service:8000"),
    "notification-service": ("NOTIFICATION_SERVICE_URL", "http://notification-service:8000"),
    "document-service": ("DOCUMENT_SERVICE_URL", "http://document-service:8000"),
    "ai-assistant-service": ("AI_SERVICE_URL", "http://ai-assistant-service:8000"),
}


@dataclass(frozen=True)
class Settings:
    upstreams: dict[str, str]
    rate_limit_per_minute: int = 120
    max_body_bytes: int = 12 * 1024 * 1024
    auth_cache_ttl_s: float = 30.0
    auth_cache_max_entries: int = 10_000
    auth_timeout_s: float = 5.0
    connect_timeout_s: float = 3.0
    health_timeout_s: float = 3.0
    rate_limit_max_keys: int = 50_000
    route_timeouts: dict[str, float] = field(default_factory=lambda: {"ai": 120.0, "ai_ingest": 600.0, "documents": 60.0, "default": 15.0})

    @classmethod
    def from_env(cls) -> "Settings":
        upstreams = {name: env(var, default).rstrip("/") for name, (var, default) in UPSTREAM_ENV.items()}
        return cls(
            upstreams=upstreams,
            rate_limit_per_minute=env("GATEWAY_RATE_LIMIT_PER_MINUTE", 120, cast=int),
            max_body_bytes=env("GATEWAY_MAX_BODY_MB", 12, cast=int) * 1024 * 1024,
            auth_cache_ttl_s=env("GATEWAY_AUTH_CACHE_TTL_SECONDS", 30.0, cast=float),
        )
