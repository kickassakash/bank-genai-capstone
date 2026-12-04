"""Typed configuration for auth-service, read once from the environment."""
from dataclasses import dataclass

from app.common.config import env

MIN_JWT_SECRET_LENGTH = 32


@dataclass(frozen=True)
class Settings:
    database_url: str
    jwt_secret: str
    jwt_expires_minutes: int
    rabbitmq_url: str | None
    admin_username: str | None
    admin_password: str | None
    bcrypt_rounds: int
    lockout_max_attempts: int
    lockout_seconds: int

    @classmethod
    def from_env(cls) -> "Settings":
        secret = env("JWT_SECRET", required=True)
        if len(secret) < MIN_JWT_SECRET_LENGTH:
            # auth-service is the token issuer: refuse to sign with a weak key.
            raise RuntimeError(f"JWT_SECRET must be at least {MIN_JWT_SECRET_LENGTH} characters")
        expires = env("JWT_EXPIRES_MINUTES", 60, int)
        if not 1 <= expires <= 24 * 60:
            raise RuntimeError("JWT_EXPIRES_MINUTES must be between 1 and 1440")
        rounds = env("BCRYPT_ROUNDS", 12, int)
        if not 4 <= rounds <= 16:
            raise RuntimeError("BCRYPT_ROUNDS must be between 4 and 16")
        return cls(
            database_url=env("DATABASE_URL", required=True),
            jwt_secret=secret,
            jwt_expires_minutes=expires,
            rabbitmq_url=env("RABBITMQ_URL"),
            admin_username=env("ADMIN_USERNAME"),
            admin_password=env("ADMIN_PASSWORD"),
            bcrypt_rounds=rounds,
            lockout_max_attempts=env("LOGIN_MAX_FAILED_ATTEMPTS", 5, int),
            lockout_seconds=env("LOGIN_LOCKOUT_SECONDS", 300, int),
        )
