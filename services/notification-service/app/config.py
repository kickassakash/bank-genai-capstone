"""Runtime settings for notification-service (read once from the environment)."""
from dataclasses import dataclass

from app.common.config import env

SERVICE_NAME = "notification-service"
QUEUE_NAME = "notification-service.events"
BINDINGS = ["transaction.#", "user.login", "document.#", "ai.escalation.#"]


@dataclass(frozen=True)
class Settings:
    database_url: str | None
    rabbitmq_url: str | None
    log_file: str
    consumer_enabled: bool
    consumer_startup_grace_s: float

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=env("DATABASE_URL"),
            rabbitmq_url=env("RABBITMQ_URL"),
            log_file=env("NOTIFICATION_LOG_FILE", "/data/notifications.jsonl"),
            consumer_enabled=env("NOTIFICATION_CONSUMER_ENABLED", True, cast=bool),
            consumer_startup_grace_s=env("CONSUMER_STARTUP_GRACE_SECONDS", 60.0, cast=float),
        )
