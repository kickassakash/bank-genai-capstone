"""Reverse proxy: route -> authenticate -> rate limit -> forward -> relay the upstream response."""
import logging
import time
from urllib.parse import quote

import httpx
from fastapi import Request
from fastapi.responses import Response

from app.auth import AuthenticatedUser, TokenValidator, bearer_token, verify_locally
from app.common.correlation import CORRELATION_HEADER, get_correlation_id
from app.common.errors import APIError
from app.common.logging import log_fields
from app.config import Settings
from app.ratelimit import RateDecision, SlidingWindowRateLimiter
from app.routing import is_blocked, is_public, is_safe_path, resolve

log = logging.getLogger("gateway.proxy")

HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
              "trailers", "transfer-encoding", "upgrade"}
# Request headers never forwarded: hop-by-hop, ones httpx recomputes, and identity/trust headers that only
# the gateway may set (a client must not be able to spoof X-User-Id or the internal token).
STRIP_REQUEST = HOP_BY_HOP | {"host", "content-length", "expect", CORRELATION_HEADER.lower(), "x-user-id",
                              "x-user-role", "x-user-name", "x-internal-token", "x-forwarded-for",
                              "x-forwarded-host", "x-forwarded-proto", "x-real-ip"}
# Response headers not relayed: hop-by-hop, framing (body is re-encoded by us), and ones our server sets.
STRIP_RESPONSE = HOP_BY_HOP | {"content-length", "content-encoding", "date", "server", CORRELATION_HEADER.lower()}
_WWW = {"WWW-Authenticate": "Bearer"}


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def upstream_headers(request: Request, user: AuthenticatedUser | None, ip: str) -> list[tuple[str, str]]:
    connection_listed = {h.strip().lower() for h in request.headers.get("connection", "").split(",") if h.strip()}
    out = [(k, v) for k, v in request.headers.items()
           if k.lower() not in STRIP_REQUEST and k.lower() not in connection_listed]
    prior = request.headers.get("x-forwarded-for")
    out += [(CORRELATION_HEADER, get_correlation_id()),
            ("X-Forwarded-For", f"{prior}, {ip}" if prior else ip),
            ("X-Forwarded-Proto", request.url.scheme),
            ("X-Forwarded-Host", request.headers.get("host", ""))]
    if user is not None:
        out += [("X-User-Id", user.user_id), ("X-User-Role", user.role)]
    return out


def relay_response(resp: httpx.Response, rate: RateDecision | None) -> Response:
    response = Response(content=resp.content, status_code=resp.status_code)
    for k, v in resp.headers.multi_items():
        if k.lower() not in STRIP_RESPONSE:
            response.raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    if rate is not None:
        response.headers["X-RateLimit-Limit"] = str(rate.limit)
        response.headers["X-RateLimit-Remaining"] = str(rate.remaining)
    return response


async def read_body(request: Request, max_bytes: int) -> bytes:
    too_large = APIError(413, "PAYLOAD_TOO_LARGE", f"Request body exceeds {max_bytes // (1024 * 1024)} MB")
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > max_bytes:
        raise too_large
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > max_bytes:
            raise too_large
        chunks.append(chunk)
    return b"".join(chunks)


class Gateway:
    def __init__(self, settings: Settings, client: httpx.AsyncClient, validator: TokenValidator,
                 limiter: SlidingWindowRateLimiter):
        self.settings = settings
        self.client = client
        self.validator = validator
        self.limiter = limiter

    def _rate(self, key: str) -> RateDecision:
        decision = self.limiter.hit(key)
        if not decision.allowed:
            log_fields(log, "rate limit exceeded", logging.WARNING, key_type=key.split(":", 1)[0],
                       retry_after_s=decision.retry_after_s)
            raise APIError(429, "RATE_LIMITED", "Too many requests, please slow down",
                           details={"retry_after_s": decision.retry_after_s, "limit_per_minute": decision.limit},
                           headers={"Retry-After": str(decision.retry_after_s)})
        return decision

    async def _authenticate(self, request: Request, ip: str) -> tuple[AuthenticatedUser, RateDecision]:
        token = bearer_token(request.headers.get("authorization"))
        if token is None:
            self._rate(f"ip:{ip}")
            raise APIError(401, "UNAUTHORIZED", "Missing or malformed bearer token", headers=_WWW)
        try:
            claims = verify_locally(token)
        except APIError:
            self._rate(f"ip:{ip}")  # failed attempts still count against the client address
            raise
        rate = self._rate(f"user:{claims['sub']}")  # before calling auth-service, to protect it
        user = await self.validator.validate(token, claims)
        return user, rate

    async def handle(self, request: Request) -> Response:
        path, method = request.url.path, request.method
        if not is_safe_path(path):
            raise APIError(400, "INVALID_PATH", "The request path is not allowed")
        route = None if is_blocked(path) else resolve(path)
        if route is None:
            raise APIError(404, "NOT_FOUND", "Resource not found")

        ip = client_ip(request)
        user: AuthenticatedUser | None = None
        if is_public(method, path):
            rate = self._rate(f"ip:{ip}")
        else:
            user, rate = await self._authenticate(request, ip)

        body = await read_body(request, self.settings.max_body_bytes)
        query = request.scope.get("query_string", b"").decode("latin-1")
        url = self.settings.upstreams[route.upstream] + quote(path, safe="/:@!$&'()*+,;=-._~")
        if query:
            url += "?" + query
        read_timeout = self.settings.route_timeouts.get(route.timeout_key, self.settings.route_timeouts["default"])
        timeout = httpx.Timeout(read_timeout, connect=self.settings.connect_timeout_s)

        start, status = time.perf_counter(), 502
        try:
            resp = await self.client.request(method, url, content=body or None,
                                             headers=upstream_headers(request, user, ip), timeout=timeout)
            status = resp.status_code
            return relay_response(resp, rate)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            status = 503
            raise APIError(503, "SERVICE_UNAVAILABLE", f"{route.upstream} is unavailable, please retry shortly")
        except httpx.TimeoutException:
            status = 504
            raise APIError(504, "GATEWAY_TIMEOUT", f"{route.upstream} did not respond within {read_timeout:g}s")
        except httpx.HTTPError as exc:
            status = 502
            log_fields(log, "upstream protocol error", logging.WARNING, upstream=route.upstream,
                       error=type(exc).__name__)
            raise APIError(502, "BAD_GATEWAY", f"{route.upstream} returned an invalid response")
        finally:
            log_fields(log, "proxied request", method=method, path=path, upstream=route.upstream, status=status,
                       duration_ms=round((time.perf_counter() - start) * 1000, 1),
                       user_id=user.user_id if user else None)
