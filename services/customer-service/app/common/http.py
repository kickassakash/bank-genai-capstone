import logging

import httpx

from .correlation import CORRELATION_HEADER, get_correlation_id
from .errors import APIError
from .security import internal_headers

log = logging.getLogger("http-client")


class ServiceClient:
    """Synchronous REST client for service-to-service calls with timeouts and error mapping.

    - forwards X-Correlation-ID automatically
    - token=...  adds the caller's Bearer JWT; internal=True adds X-Internal-Token
    - timeout -> APIError 504 DOWNSTREAM_TIMEOUT, connection error -> 503 DOWNSTREAM_UNAVAILABLE
    - downstream {"error": {...}} bodies are re-raised as APIError with the same status/code
    - GET requests are retried once on timeout/connection errors
    """

    def __init__(self, name: str, base_url: str, timeout: float = 5.0):
        self.name = name
        self._client = httpx.Client(base_url=base_url.rstrip("/"),
                                    timeout=httpx.Timeout(timeout, connect=2.0))

    def request(self, method: str, path: str, *, token: str | None = None, internal: bool = False,
                json=None, params=None, headers: dict | None = None, raw: bool = False,
                timeout: float | None = None):
        hdrs = {CORRELATION_HEADER: get_correlation_id()}
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        if internal:
            hdrs.update(internal_headers())
        if headers:
            hdrs.update(headers)
        attempts = 2 if method.upper() == "GET" else 1
        resp = None
        for attempt in range(1, attempts + 1):
            try:
                kwargs = {"json": json, "params": params, "headers": hdrs}
                if timeout is not None:
                    kwargs["timeout"] = timeout
                resp = self._client.request(method, path, **kwargs)
                break
            except httpx.TimeoutException:
                log.warning("downstream timeout", extra={"fields": {"target": self.name, "path": path, "attempt": attempt}})
                if attempt == attempts:
                    raise APIError(504, "DOWNSTREAM_TIMEOUT", f"{self.name} did not respond in time")
            except httpx.TransportError as exc:
                log.warning("downstream unavailable", extra={"fields": {"target": self.name, "path": path, "error": str(exc)}})
                if attempt == attempts:
                    raise APIError(503, "DOWNSTREAM_UNAVAILABLE", f"{self.name} is unavailable")
        if resp.status_code >= 400:
            try:
                err = resp.json()["error"]
                code, message, details = err.get("code", "DOWNSTREAM_ERROR"), err.get("message", ""), err.get("details")
            except (ValueError, KeyError, TypeError):
                raise APIError(502, "DOWNSTREAM_ERROR", f"{self.name} returned HTTP {resp.status_code}")
            raise APIError(resp.status_code, code, message, details)
        if raw:
            return resp
        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    def get(self, path: str, **kw):
        return self.request("GET", path, **kw)

    def post(self, path: str, **kw):
        return self.request("POST", path, **kw)

    def close(self) -> None:
        self._client.close()
