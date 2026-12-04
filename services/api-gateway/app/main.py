"""api-gateway: single public entry point (routing, authentication, rate limiting, static UI)."""
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.auth import TokenValidator
from app.common.app_factory import create_app
from app.common.logging import log_fields
from app.config import SERVICE_NAME, Settings
from app.health import aggregate
from app.proxy import Gateway
from app.ratelimit import SlidingWindowRateLimiter

log = logging.getLogger("api-gateway")
STATIC_DIR = Path(__file__).resolve().parent / "static"
PROXY_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]


def create_application(settings: Settings | None = None, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    """transport is injectable so tests can mock every upstream with httpx.MockTransport."""
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        client = httpx.AsyncClient(
            transport=transport, follow_redirects=False, trust_env=False,
            timeout=httpx.Timeout(settings.route_timeouts["default"], connect=settings.connect_timeout_s),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=50))
        validator = TokenValidator(client, settings.upstreams["auth-service"], ttl_s=settings.auth_cache_ttl_s,
                                   max_entries=settings.auth_cache_max_entries, timeout_s=settings.auth_timeout_s)
        limiter = SlidingWindowRateLimiter(settings.rate_limit_per_minute, 60.0, settings.rate_limit_max_keys)
        app.state.client = client
        app.state.gateway = Gateway(settings, client, validator, limiter)
        log_fields(log, "gateway started", upstreams=settings.upstreams,
                   rate_limit_per_minute=settings.rate_limit_per_minute)
        try:
            yield
        finally:
            await client.aclose()

    app = create_app(SERVICE_NAME, "Kestrel Bank - API Gateway", lifespan=lifespan,
                     description="Routes /auth, /customers, /accounts, /transactions, /notifications, /documents "
                                 "and /ai to the owning microservice; validates JWTs and rate-limits callers.")

    @app.get("/health/services", tags=["health"], summary="Aggregated health of every backend service")
    async def health_services(request: Request):
        return await aggregate(request.app.state.client, settings.upstreams, settings.health_timeout_s)

    @app.get("/", include_in_schema=False)
    @app.get("/ui", include_in_schema=False)
    async def ui_root():
        return RedirectResponse("/ui/", status_code=302)

    app.mount("/ui", StaticFiles(directory=STATIC_DIR, html=True, check_dir=False), name="ui")

    @app.api_route("/{full_path:path}", methods=PROXY_METHODS, include_in_schema=False)
    async def proxy(request: Request, full_path: str):
        return await request.app.state.gateway.handle(request)

    return app


app = create_application()
