"""create_app(): logging + correlation IDs + structured errors + /health for every service."""
import logging
from typing import Callable

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .correlation import CorrelationIdMiddleware
from .errors import install_error_handlers
from .logging import setup_logging

log = logging.getLogger("health")


def create_app(service_name: str, title: str, version: str = "1.0.0", lifespan=None,
               description: str = "") -> FastAPI:
    setup_logging(service_name)
    app = FastAPI(title=title, version=version, lifespan=lifespan, description=description)
    app.add_middleware(CorrelationIdMiddleware)
    install_error_handlers(app)
    app.state.service_name = service_name
    app.state.health_checks: dict[str, Callable[[], object]] = {}

    @app.get("/health", tags=["health"], summary="Liveness and readiness")
    def health():
        checks, ok = {}, True
        for name, fn in app.state.health_checks.items():
            try:
                result = fn()
                if result is False:
                    raise RuntimeError("check returned False")
                checks[name] = "ok"
            except Exception as exc:
                ok = False
                checks[name] = f"error: {str(exc)[:120]}"
        body = {"status": "ok" if ok else "degraded", "service": service_name, "version": version, "checks": checks}
        if not ok:
            log.warning("health degraded", extra={"fields": {"checks": checks}})
        return JSONResponse(status_code=200 if ok else 503, content=body)

    return app
