import datetime
import json
import os
import sys
import uuid
from pathlib import Path

os.environ.setdefault("JWT_SECRET", "test-secret-for-the-api-gateway-0123456789abc")
os.environ.setdefault("INTERNAL_SERVICE_TOKEN", "test-internal-token")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402
import jwt  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.config import UPSTREAM_ENV, Settings  # noqa: E402
from app.main import create_application  # noqa: E402

UPSTREAMS = {name: f"http://{name}:8000" for name in UPSTREAM_ENV}


def make_token(user_id: str = "user-1", role: str = "CUSTOMER", minutes: int = 10, secret: str | None = None) -> str:
    now = datetime.datetime.now(datetime.timezone.utc)
    claims = {"sub": user_id, "username": "alice", "role": role, "iss": "kestrel-auth", "iat": now,
              "exp": now + datetime.timedelta(minutes=minutes), "jti": str(uuid.uuid4())}
    return jwt.encode(claims, secret or os.environ["JWT_SECRET"], algorithm="HS256")


class Upstreams:
    """Programmable fake of every backend service, used through httpx.MockTransport."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.validate_calls = 0
        self.auth_mode = "ok"           # ok | reject | down
        self.overrides = {}             # host -> callable(request) -> httpx.Response (or raises)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "auth-service" and request.url.path == "/auth/validate":
            self.validate_calls += 1
            if self.auth_mode == "down":
                raise httpx.ConnectError("connection refused", request=request)
            if self.auth_mode == "reject":
                return httpx.Response(401, json={"error": {"code": "UNAUTHORIZED", "message": "disabled"}})
            token = request.headers["authorization"].split(" ", 1)[1]
            claims = jwt.decode(token, options={"verify_signature": False})
            return httpx.Response(200, json={"valid": True, "user_id": claims["sub"], "username": "alice",
                                             "role": claims["role"]})
        self.requests.append(request)
        if host in self.overrides:
            return self.overrides[host](request)
        echo = {"service": host, "method": request.method, "path": request.url.path,
                "query": request.url.query.decode(), "body_len": len(request.content),
                "headers": {k.lower(): v for k, v in request.headers.items()}}
        return httpx.Response(200, content=json.dumps(echo).encode(),
                              headers={"content-type": "application/json", "x-upstream": host,
                                       "connection": "keep-alive", "Idempotent-Replayed": "true"})


@pytest.fixture
def upstreams():
    return Upstreams()


def build_client(upstreams: Upstreams, **settings_overrides) -> TestClient:
    settings = Settings(upstreams=dict(UPSTREAMS), **settings_overrides)
    return TestClient(create_application(settings=settings, transport=httpx.MockTransport(upstreams)))


@pytest.fixture
def client(upstreams):
    with build_client(upstreams) as c:
        yield c


@pytest.fixture
def auth():
    return {"Authorization": f"Bearer {make_token()}"}
