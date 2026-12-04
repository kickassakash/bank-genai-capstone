"""Token verification for the gateway.

1. Verify the JWT signature/expiry locally (cheap reject of forged or expired tokens).
2. Validate with auth-service GET /auth/validate (catches disabled/deleted users), caching positive
   results for a short TTL keyed by sha256(token) so the raw token is never stored.
"""
import hashlib
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable

import httpx

from app.common.correlation import CORRELATION_HEADER, get_correlation_id
from app.common.errors import APIError
from app.common.logging import log_fields
from app.common.security import decode_token

log = logging.getLogger("gateway.auth")
_WWW = {"WWW-Authenticate": "Bearer"}


@dataclass(frozen=True)
class AuthenticatedUser:
    user_id: str
    username: str
    role: str


def bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    token = token.strip()
    return token if scheme.lower() == "bearer" and token else None


def verify_locally(token: str) -> dict:
    """Raises APIError 401 (INVALID_TOKEN / TOKEN_EXPIRED) for forged, malformed or expired tokens."""
    return decode_token(token)


class TokenValidator:
    def __init__(self, client: httpx.AsyncClient, auth_base_url: str, ttl_s: float = 30.0,
                 max_entries: int = 10_000, timeout_s: float = 5.0, clock: Callable[[], float] = time.monotonic):
        self.client = client
        self.url = f"{auth_base_url.rstrip('/')}/auth/validate"
        self.ttl_s = ttl_s
        self.max_entries = max_entries
        self.timeout_s = timeout_s
        self.clock = clock
        self._cache: OrderedDict[str, tuple[float, AuthenticatedUser]] = OrderedDict()

    @staticmethod
    def _key(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def _cached(self, key: str) -> AuthenticatedUser | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        expires_at, user = entry
        if expires_at <= self.clock():
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return user

    def _store(self, key: str, user: AuthenticatedUser) -> None:
        self._cache[key] = (self.clock() + self.ttl_s, user)
        self._cache.move_to_end(key)
        while len(self._cache) > self.max_entries:
            self._cache.popitem(last=False)

    async def validate(self, token: str, claims: dict) -> AuthenticatedUser:
        key = self._key(token)
        user = self._cached(key)
        if user is not None:
            return user
        try:
            resp = await self.client.get(
                self.url, timeout=self.timeout_s,
                headers={"Authorization": f"Bearer {token}", CORRELATION_HEADER: get_correlation_id()})
        except httpx.HTTPError as exc:
            log_fields(log, "auth-service unreachable", logging.WARNING, error=type(exc).__name__)
            raise APIError(503, "SERVICE_UNAVAILABLE", "Authentication service is unavailable, please retry shortly")
        if resp.status_code in (401, 403):
            raise APIError(401, "UNAUTHORIZED", "Token is no longer valid", headers=_WWW)
        if resp.status_code != 200:
            log_fields(log, "auth-service validation error", logging.WARNING, status=resp.status_code)
            raise APIError(503, "SERVICE_UNAVAILABLE", "Authentication service is unavailable, please retry shortly")
        try:
            body = resp.json()
        except ValueError:
            raise APIError(503, "SERVICE_UNAVAILABLE", "Authentication service returned an invalid response")
        if not body.get("valid") or str(body.get("user_id")) != str(claims.get("sub")):
            raise APIError(401, "UNAUTHORIZED", "Token is no longer valid", headers=_WWW)
        user = AuthenticatedUser(user_id=str(body["user_id"]), username=str(body.get("username") or ""),
                                 role=str(body.get("role") or claims.get("role")))
        self._store(key, user)
        return user
