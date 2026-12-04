import os

# Environment must be set before the app package is imported (app.main builds `app` at import time).
os.environ["JWT_SECRET"] = "test-secret-key-that-is-at-least-32-characters-long"
os.environ["INTERNAL_SERVICE_TOKEN"] = "test-internal-token"
# Never connected to: tests inject an in-memory SQLite engine into build_app().
os.environ["DATABASE_URL"] = "postgresql+psycopg://test:test@localhost:5432/test"

import time  # noqa: E402
import uuid  # noqa: E402

import jwt  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.main import build_app  # noqa: E402

INTERNAL = {"X-Internal-Token": os.environ["INTERNAL_SERVICE_TOKEN"]}

VALID_PROFILE = {
    "full_name": "Asha Kumar",
    "email": "Asha.Kumar@Example.com",
    "phone": "98765 43210",
    "date_of_birth": "1990-05-17",
    "address": "12 MG Road, Bengaluru 560001",
}


def make_token(user_id: str | None = None, role: str = "CUSTOMER", username: str = "user",
               expires_in: int = 3600, secret: str | None = None) -> str:
    now = int(time.time())
    claims = {"sub": user_id or str(uuid.uuid4()), "username": username, "role": role, "iat": now,
              "exp": now + expires_in, "iss": "kestrel-auth", "jti": uuid.uuid4().hex}
    return jwt.encode(claims, secret or os.environ["JWT_SECRET"], algorithm="HS256")


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def client():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with TestClient(build_app(engine=engine)) as c:
        yield c
    engine.dispose()


@pytest.fixture
def user_id():
    return str(uuid.uuid4())


@pytest.fixture
def customer_headers(user_id):
    return auth(make_token(user_id, username="asha"))


@pytest.fixture
def admin_headers():
    return auth(make_token(role="ADMIN", username="admin"))


@pytest.fixture
def profile(client, customer_headers):
    resp = client.post("/customers", json=VALID_PROFILE, headers=customer_headers)
    assert resp.status_code == 201, resp.text
    return resp.json()
