import hmac
from dataclasses import dataclass

import jwt
from fastapi import Depends, Header
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import env
from .errors import APIError

JWT_ALGORITHM = "HS256"
JWT_ISSUER = "kestrel-auth"
ROLE_CUSTOMER = "CUSTOMER"
ROLE_ADMIN = "ADMIN"

_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class CurrentUser:
    user_id: str
    username: str
    role: str
    token: str

    @property
    def is_admin(self) -> bool:
        return self.role == ROLE_ADMIN


def _secret() -> str:
    return env("JWT_SECRET", required=True)


def decode_token(token: str) -> dict:
    try:
        return jwt.decode(token, _secret(), algorithms=[JWT_ALGORITHM], issuer=JWT_ISSUER,
                          options={"require": ["exp", "sub", "role", "iss"]})
    except jwt.ExpiredSignatureError:
        raise APIError(401, "TOKEN_EXPIRED", "Token has expired", headers={"WWW-Authenticate": "Bearer"})
    except jwt.PyJWTError:
        raise APIError(401, "INVALID_TOKEN", "Invalid token", headers={"WWW-Authenticate": "Bearer"})


def user_from_token(token: str) -> CurrentUser:
    claims = decode_token(token)
    return CurrentUser(user_id=str(claims["sub"]), username=str(claims.get("username", "")),
                       role=str(claims["role"]), token=token)


def get_current_user(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> CurrentUser:
    """FastAPI dependency: verifies the Bearer JWT locally and returns the caller."""
    if creds is None or not creds.credentials:
        raise APIError(401, "UNAUTHORIZED", "Missing bearer token", headers={"WWW-Authenticate": "Bearer"})
    return user_from_token(creds.credentials)


def require_admin(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
    if not user.is_admin:
        raise APIError(403, "FORBIDDEN", "Administrator role required")
    return user


def require_internal(x_internal_token: str | None = Header(default=None, alias="X-Internal-Token")) -> None:
    """FastAPI dependency for /internal/* routes (service-to-service only)."""
    expected = env("INTERNAL_SERVICE_TOKEN", required=True)
    if not x_internal_token or not hmac.compare_digest(x_internal_token, expected):
        raise APIError(403, "INTERNAL_ONLY", "This endpoint is for internal service calls only")


def internal_headers() -> dict:
    return {"X-Internal-Token": env("INTERNAL_SERVICE_TOKEN", required=True)}
