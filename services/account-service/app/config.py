"""Service settings, read once from the environment."""
from dataclasses import dataclass

from app.common.config import env

SERVICE_NAME = "account-service"


@dataclass(frozen=True)
class Settings:
    database_url: str
    customer_service_url: str
    downstream_timeout_seconds: float

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=env("DATABASE_URL", required=True),
            customer_service_url=env("CUSTOMER_SERVICE_URL", "http://customer-service:8000"),
            downstream_timeout_seconds=env("DOWNSTREAM_TIMEOUT_SECONDS", 5.0, cast=float),
        )
