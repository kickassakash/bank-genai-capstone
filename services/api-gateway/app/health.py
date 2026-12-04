"""GET /health/services: concurrent fan-out to every service's /health."""
import asyncio
import time

import httpx

from app.common.correlation import CORRELATION_HEADER, get_correlation_id


async def probe(client: httpx.AsyncClient, name: str, base_url: str, timeout_s: float) -> tuple[str, dict]:
    start = time.perf_counter()
    result: dict = {"status": "unreachable", "http_status": None}
    try:
        resp = await client.get(f"{base_url}/health", timeout=timeout_s,
                                headers={CORRELATION_HEADER: get_correlation_id()})
        result["http_status"] = resp.status_code
        try:
            body = resp.json()
        except ValueError:
            body = {}
        reported = body.get("status") if isinstance(body, dict) else None
        result["status"] = "ok" if resp.status_code == 200 and reported in (None, "ok") else (reported or "error")
        if isinstance(body, dict) and isinstance(body.get("checks"), dict):
            result["checks"] = body["checks"]
    except httpx.TimeoutException:
        result["status"] = "timeout"
    except httpx.HTTPError as exc:
        result["error"] = type(exc).__name__
    result["latency_ms"] = round((time.perf_counter() - start) * 1000, 1)
    return name, result


async def aggregate(client: httpx.AsyncClient, upstreams: dict[str, str], timeout_s: float) -> dict:
    results = await asyncio.gather(*(probe(client, n, url, timeout_s) for n, url in upstreams.items()))
    services = dict(results)
    overall = "ok" if all(s["status"] == "ok" for s in services.values()) else "degraded"
    return {"status": overall, "services": services}
