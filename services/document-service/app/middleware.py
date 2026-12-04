"""Reject oversized uploads from the Content-Length header before the multipart body is parsed."""
from app.common.config import env
from app.common.errors import error_body
from fastapi.responses import JSONResponse

# Allowance for multipart boundaries and part headers on top of the file itself.
MULTIPART_OVERHEAD_BYTES = 64 * 1024


class UploadSizeLimitMiddleware:
    """Pure ASGI middleware. Must run inside CorrelationIdMiddleware so errors carry the correlation ID."""

    def __init__(self, app, path: str = "/documents"):
        self.app = app
        self.path = path

    @staticmethod
    def _max_bytes(scope) -> int:
        settings = getattr(getattr(scope.get("app"), "state", None), "settings", None)
        if settings is not None:
            return settings.max_upload_bytes
        return env("MAX_UPLOAD_MB", 10, cast=int) * 1024 * 1024

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("method") == "POST" and scope.get("path", "").rstrip("/") == self.path:
            length = None
            for key, value in scope.get("headers") or []:
                if key == b"content-length":
                    try:
                        length = int(value)
                    except ValueError:
                        length = None
                    break
            max_bytes = self._max_bytes(scope)
            if length is not None and length > max_bytes + MULTIPART_OVERHEAD_BYTES:
                mb = max_bytes // (1024 * 1024)
                response = JSONResponse(status_code=413, content=error_body(
                    "FILE_TOO_LARGE", f"File exceeds the maximum upload size of {mb} MB", {"max_mb": mb}))
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
