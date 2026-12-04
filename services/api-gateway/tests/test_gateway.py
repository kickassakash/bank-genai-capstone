import httpx
import pytest

from app.ratelimit import SlidingWindowRateLimiter
from app.routing import is_safe_path, resolve
from conftest import build_client, make_token


@pytest.mark.parametrize("path,service", [
    ("/auth/me", "auth-service"),
    ("/customers", "customer-service"),
    ("/customers/me", "customer-service"),
    ("/accounts", "account-service"),
    ("/accounts/KB10000001", "account-service"),
    ("/accounts/KB10000001/statement", "transaction-service"),
    ("/transactions/deposit", "transaction-service"),
    ("/notifications/me", "notification-service"),
    ("/documents/fees.pdf/metadata", "document-service"),
    ("/ai/chat", "ai-assistant-service"),
])
def test_routing_table(client, auth, path, service):
    r = client.get(path, headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["service"] == service and body["path"] == path


def test_route_resolution_unit():
    assert resolve("/accountsX") is None
    assert resolve("/ai") is None
    assert resolve("/accounts/KB1/statement").upstream == "transaction-service"
    assert not is_safe_path("/accounts/../internal/postings")
    assert not is_safe_path("//internal/x")


def test_forwards_method_query_body_and_identity_headers(client, upstreams):
    token = make_token("user-42")
    r = client.post("/transactions/transfer?x=1&y=two", content=b'{"amount":"10.00"}',
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                             "X-Correlation-ID": "corr-abc", "X-User-Id": "spoofed", "X-User-Role": "ADMIN",
                             "X-Internal-Token": "guess"})
    assert r.status_code == 200
    echo = r.json()
    assert echo["method"] == "POST" and echo["query"] == "x=1&y=two" and echo["body_len"] == 18
    h = echo["headers"]
    assert h["authorization"] == f"Bearer {token}"
    assert h["content-type"] == "application/json"
    assert h["x-correlation-id"] == "corr-abc"
    assert h["x-user-id"] == "user-42" and h["x-user-role"] == "CUSTOMER"
    assert "x-internal-token" not in h
    assert h["x-forwarded-for"]
    # response: upstream headers relayed, hop-by-hop dropped, correlation id echoed
    assert r.headers["x-upstream"] == "transaction-service"
    assert r.headers["idempotent-replayed"] == "true"
    assert r.headers["x-correlation-id"] == "corr-abc"
    assert "x-ratelimit-remaining" in r.headers


def test_upstream_error_status_and_body_are_relayed(client, upstreams, auth):
    upstreams.overrides["account-service"] = lambda req: httpx.Response(
        403, json={"error": {"code": "FORBIDDEN", "message": "not yours", "correlation_id": "c", "details": {}}})
    r = client.get("/accounts/KB99999999", headers=auth)
    assert r.status_code == 403 and r.json()["error"]["code"] == "FORBIDDEN"


def test_missing_token_is_401(client, upstreams):
    r = client.get("/accounts")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "UNAUTHORIZED"
    assert r.headers["www-authenticate"] == "Bearer"
    assert upstreams.requests == []


def test_forged_and_expired_tokens_rejected_locally(client, upstreams):
    forged = make_token(secret="another-secret-that-is-long-enough-1234567")
    r = client.get("/accounts", headers={"Authorization": f"Bearer {forged}"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "INVALID_TOKEN"
    expired = make_token(minutes=-5)
    r = client.get("/accounts", headers={"Authorization": f"Bearer {expired}"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "TOKEN_EXPIRED"
    assert upstreams.validate_calls == 0


def test_public_routes_need_no_token(client, upstreams):
    assert client.post("/auth/login", json={"username": "a", "password": "b"}).status_code == 200
    assert client.post("/auth/register", json={"username": "a", "password": "b"}).status_code == 200
    assert client.get("/auth/login").status_code == 401  # only POST is public


def test_auth_service_rejection_is_401(client, upstreams, auth):
    upstreams.auth_mode = "reject"
    r = client.get("/accounts", headers=auth)
    assert r.status_code == 401 and r.json()["error"]["code"] == "UNAUTHORIZED"


def test_auth_service_down_is_503(client, upstreams, auth):
    upstreams.auth_mode = "down"
    r = client.get("/accounts", headers=auth)
    assert r.status_code == 503 and r.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


def test_positive_validation_is_cached(client, upstreams, auth):
    for _ in range(3):
        assert client.get("/accounts", headers=auth).status_code == 200
    assert upstreams.validate_calls == 1
    other = {"Authorization": f"Bearer {make_token('user-2')}"}
    client.get("/accounts", headers=other)
    assert upstreams.validate_calls == 2


@pytest.mark.parametrize("path", ["/internal/accounts/KB10000001", "/internal/postings", "/INTERNAL/x",
                                  "/accounts/../internal/postings", "/accounts/%2e%2e/internal/postings"])
def test_internal_paths_blocked(client, upstreams, auth, path):
    r = client.get(path, headers=auth)
    assert r.status_code in (400, 404)
    assert "error" in r.json()
    assert upstreams.requests == []


def test_unknown_route_404(client, auth):
    r = client.get("/nope", headers=auth)
    assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"


def test_rate_limit_per_user(upstreams):
    with build_client(upstreams, rate_limit_per_minute=3) as c:
        h = {"Authorization": f"Bearer {make_token('user-rl')}"}
        assert [c.get("/accounts", headers=h).status_code for _ in range(3)] == [200, 200, 200]
        r = c.get("/accounts", headers=h)
        assert r.status_code == 429
        assert r.json()["error"]["code"] == "RATE_LIMITED"
        assert int(r.headers["retry-after"]) >= 1
        # a different user has its own window
        assert c.get("/accounts", headers={"Authorization": f"Bearer {make_token('user-x')}"}).status_code == 200


def test_rate_limit_anonymous_by_ip(upstreams):
    with build_client(upstreams, rate_limit_per_minute=2) as c:
        codes = [c.post("/auth/login", json={}).status_code for _ in range(3)]
        assert codes == [200, 200, 429]


def test_sliding_window_unit():
    now = [0.0]
    rl = SlidingWindowRateLimiter(2, 60, clock=lambda: now[0])
    assert rl.hit("k").allowed and rl.hit("k").allowed
    d = rl.hit("k")
    assert not d.allowed and d.retry_after_s == 60
    now[0] = 30.0
    assert not rl.hit("k").allowed
    now[0] = 60.5
    assert rl.hit("k").allowed


def test_upstream_timeout_is_504(client, upstreams, auth):
    def slow(req):
        raise httpx.ReadTimeout("timed out", request=req)
    upstreams.overrides["ai-assistant-service"] = slow
    r = client.post("/ai/chat", json={"question": "hi"}, headers=auth)
    assert r.status_code == 504 and r.json()["error"]["code"] == "GATEWAY_TIMEOUT"


def test_upstream_connect_error_is_503(client, upstreams, auth):
    def down(req):
        raise httpx.ConnectError("refused", request=req)
    upstreams.overrides["customer-service"] = down
    r = client.get("/customers/me", headers=auth)
    assert r.status_code == 503 and r.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


def test_route_timeouts(client, upstreams, auth):
    seen = {}

    def capture(req):
        seen[req.url.host] = req.extensions["timeout"]["read"]
        return httpx.Response(200, json={})
    for host in ("ai-assistant-service", "document-service", "account-service"):
        upstreams.overrides[host] = capture
    client.post("/ai/chat", json={}, headers=auth)
    client.get("/documents", headers=auth)
    client.get("/accounts", headers=auth)
    assert seen == {"ai-assistant-service": 120.0, "document-service": 60.0, "account-service": 15.0}
    client.post("/ai/ingest", json={}, headers=auth)
    assert seen["ai-assistant-service"] == 600.0


def test_body_too_large_is_413(upstreams):
    with build_client(upstreams, max_body_bytes=100) as c:
        h = {"Authorization": f"Bearer {make_token()}"}
        r = c.post("/documents", content=b"x" * 101, headers=h)
        assert r.status_code == 413 and r.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"
        assert upstreams.requests == []


def test_gateway_health_is_independent(upstreams):
    def broken(request):
        raise httpx.ConnectError("down", request=request)
    with build_client(upstreams) as c:
        c.app.state.client._transport = httpx.MockTransport(broken)
        r = c.get("/health")
        assert r.status_code == 200 and r.json()["service"] == "api-gateway"


def test_health_services_aggregation(client, upstreams):
    def healthy(req):
        return httpx.Response(200, json={"status": "ok", "service": req.url.host, "checks": {"db": "ok"}})

    def degraded(req):
        return httpx.Response(503, json={"status": "degraded", "checks": {"db": "error: x"}})

    def down(req):
        raise httpx.ConnectError("refused", request=req)

    def slow(req):
        raise httpx.ReadTimeout("slow", request=req)

    for host in ("auth-service", "customer-service", "account-service", "transaction-service"):
        upstreams.overrides[host] = healthy
    upstreams.overrides["notification-service"] = degraded
    upstreams.overrides["document-service"] = down
    upstreams.overrides["ai-assistant-service"] = slow
    # auth-service /health goes through the override (only /auth/validate is special-cased)
    r = client.get("/health/services")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "degraded"
    s = body["services"]
    assert len(s) == 7
    assert s["account-service"]["status"] == "ok" and s["account-service"]["http_status"] == 200
    assert "latency_ms" in s["account-service"]
    assert s["notification-service"] == {**s["notification-service"], "status": "degraded", "http_status": 503}
    assert s["document-service"]["status"] == "unreachable" and s["document-service"]["http_status"] is None
    assert s["ai-assistant-service"]["status"] == "timeout"


def test_health_services_all_ok(client, upstreams):
    for host in ("auth-service", "customer-service", "account-service", "transaction-service",
                 "notification-service", "document-service", "ai-assistant-service"):
        upstreams.overrides[host] = lambda req: httpx.Response(200, json={"status": "ok"})
    assert client.get("/health/services").json()["status"] == "ok"


def test_root_redirects_to_ui(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/ui/"
