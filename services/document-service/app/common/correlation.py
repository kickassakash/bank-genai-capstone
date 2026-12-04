import contextvars
import logging
import re
import time
import uuid

CORRELATION_HEADER = "X-Correlation-ID"
_VALID = re.compile(r"^[A-Za-z0-9._:-]{1,100}$")

correlation_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("correlation_id", default="-")
_access_log = logging.getLogger("access")


def get_correlation_id() -> str:
    return correlation_id_var.get()


def set_correlation_id(value: str | None) -> str:
    """Set the correlation ID for the current context (e.g. in a consumer thread). Returns the value used."""
    cid = value if value and _VALID.match(value) else str(uuid.uuid4())
    correlation_id_var.set(cid)
    return cid


class CorrelationIdMiddleware:
    """Pure ASGI middleware: reads/creates X-Correlation-ID, echoes it, writes one access-log line."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = None
        for k, v in scope.get("headers") or []:
            if k == b"x-correlation-id":
                incoming = v.decode("latin-1").strip()
                break
        cid = incoming if incoming and _VALID.match(incoming) else str(uuid.uuid4())
        token = correlation_id_var.set(cid)
        start = time.perf_counter()
        status = {"code": 500}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
                headers = [h for h in message.get("headers", []) if h[0].lower() != b"x-correlation-id"]
                headers.append((b"x-correlation-id", cid.encode("latin-1")))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            path = scope.get("path", "")
            if not path.startswith("/health"):
                _access_log.info(
                    "request completed",
                    extra={"fields": {
                        "method": scope.get("method"), "path": path, "status": status["code"],
                        "duration_ms": round((time.perf_counter() - start) * 1000, 1),
                    }},
                )
            correlation_id_var.reset(token)
