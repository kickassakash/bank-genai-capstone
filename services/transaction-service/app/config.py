"""Service settings, read once from the environment."""
from dataclasses import dataclass

from app.common.config import env

SERVICE_NAME = "transaction-service"


@dataclass(frozen=True)
class Settings:
    database_url: str
    account_service_url: str
    rabbitmq_url: str
    downstream_timeout_seconds: float
    outbox_poll_interval_seconds: float
    outbox_batch_size: int
    outbox_max_backoff_seconds: float

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=env("DATABASE_URL", required=True),
            account_service_url=env("ACCOUNT_SERVICE_URL", "http://account-service:8000"),
            rabbitmq_url=env("RABBITMQ_URL", "amqp://guest:guest@rabbitmq:5672/%2F"),
            downstream_timeout_seconds=env("DOWNSTREAM_TIMEOUT_SECONDS", 5.0, cast=float),
            outbox_poll_interval_seconds=env("OUTBOX_POLL_INTERVAL_SECONDS", 1.0, cast=float),
            outbox_batch_size=env("OUTBOX_BATCH_SIZE", 50, cast=int),
            outbox_max_backoff_seconds=env("OUTBOX_MAX_BACKOFF_SECONDS", 30.0, cast=float),
        )
