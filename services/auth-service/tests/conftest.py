import os

# Environment must be set before the app package is imported (app.main builds `app` at import time).
os.environ["JWT_SECRET"] = "test-secret-key-that-is-at-least-32-characters-long"
os.environ["INTERNAL_SERVICE_TOKEN"] = "test-internal-token"
# Never connected to: tests inject an in-memory SQLite engine into build_app().
os.environ["DATABASE_URL"] = "postgresql+psycopg://test:test@localhost:5432/test"
os.environ["ADMIN_USERNAME"] = "Admin"
os.environ["ADMIN_PASSWORD"] = "Adm1n-Sup3r-Secret!"
os.environ["BCRYPT_ROUNDS"] = "4"  # fast hashing in tests
os.environ["JWT_EXPIRES_MINUTES"] = "60"
os.environ.pop("RABBITMQ_URL", None)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.main import build_app  # noqa: E402
from app.settings import Settings  # noqa: E402

ADMIN_PASSWORD = os.environ["ADMIN_PASSWORD"]


class FakePublisher:
    """Stands in for app.common.events.EventPublisher (no RabbitMQ needed)."""

    def __init__(self):
        self.events: list[dict] = []
        self.fail = False
        self.calls = 0

    def publish(self, event: dict, routing_key: str | None = None) -> None:
        self.calls += 1
        if self.fail:
            raise RuntimeError("publish failed: connection refused")
        self.events.append(event)

    def healthy(self) -> bool:
        return not self.fail

    def close(self) -> None:
        pass


def sqlite_engine():
    return create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)


@pytest.fixture
def publisher():
    return FakePublisher()


@pytest.fixture
def engine():
    eng = sqlite_engine()
    yield eng
    eng.dispose()


@pytest.fixture
def make_client(engine, publisher):
    """Factory: make_client(**settings_overrides) -> started TestClient sharing the test engine."""
    clients = []

    def _make(**overrides):
        settings = Settings.from_env()
        if overrides:
            from dataclasses import replace
            settings = replace(settings, **overrides)
        c = TestClient(build_app(settings=settings, engine=engine, publisher=publisher))
        c.__enter__()
        clients.append(c)
        return c

    yield _make
    for c in clients:
        c.__exit__(None, None, None)


@pytest.fixture
def client(make_client):
    return make_client()


@pytest.fixture
def register(client):
    def _register(username="asha.k", password="s3cure-pass", email=None):
        body = {"username": username, "password": password}
        if email:
            body["email"] = email
        return client.post("/auth/register", json=body)

    return _register


@pytest.fixture
def login(client):
    def _login(username="asha.k", password="s3cure-pass"):
        return client.post("/auth/login", json={"username": username, "password": password})

    return _login


@pytest.fixture
def customer_token(register, login):
    assert register().status_code == 201
    resp = login()
    assert resp.status_code == 200
    return resp.json()["access_token"]


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}
