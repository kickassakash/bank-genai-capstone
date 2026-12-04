"""Runtime settings for document-service (read once at startup from the environment)."""
from dataclasses import dataclass

from app.common.config import env

SERVICE_NAME = "document-service"


@dataclass(frozen=True)
class Settings:
    connection_string: str | None
    container: str
    max_upload_mb: int
    rabbitmq_url: str | None
    health_cache_seconds: float

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024


def load_settings() -> Settings:
    return Settings(
        connection_string=env("AZURE_STORAGE_CONNECTION_STRING"),
        container=env("AZURE_STORAGE_CONTAINER", "bank-policies"),
        max_upload_mb=env("MAX_UPLOAD_MB", 10, cast=int),
        rabbitmq_url=env("RABBITMQ_URL"),
        health_cache_seconds=env("BLOB_HEALTH_CACHE_SECONDS", 30.0, cast=float),
    )
