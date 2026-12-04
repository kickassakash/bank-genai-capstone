import datetime
import os
import sys
import uuid
from decimal import Decimal
from pathlib import Path

# Environment must be set before the app (and app.common) is imported.
os.environ.setdefault("JWT_SECRET", "test-secret-test-secret-test-secret-0123456789")
os.environ.setdefault("INTERNAL_SERVICE_TOKEN", "test-internal-token")
# Never connected to: tests build their own app on an in-memory SQLite engine.
os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://test:test@localhost:5432/test")
os.environ.setdefault("CUSTOMER_SERVICE_URL", "http://customer-service.invalid:8000")
os.environ.setdefault("LOG_LEVEL", "WARNING")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jwt  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.common.errors import APIError  # noqa: E402
from app.main import build_app  # noqa: E402

INTERNAL = {"X-Internal-Token": os.environ["INTERNAL_SERVICE_TOKEN"]}


def make_token(user_id: str, role: str = "CUSTOMER", username: str = "user") -> str:
    now = datetime.datetime.now(datetime.timezone.utc)
    claims = {"sub": user_id, "username": username, "role": role, "iss": "kestrel-auth",
              "iat": now, "exp": now + datetime.timedelta(minutes=30), "jti": str(uuid.uuid4())}
    return jwt.encode(claims, os.environ["JWT_SECRET"], algorithm="HS256")


def auth(user_id: str, role: str = "CUSTOMER") -> dict:
    return {"Authorization": f"Bearer {make_token(user_id, role)}"}


class FakeCustomerClient:
    """In-process stand-in for customer-service."""

    def __init__(self):
        self.profiles: dict[str, dict] = {}
        self.error: APIError | None = None

    def add(self, user_id: str) -> dict:
        profile = {"customer_id": f"cust-{user_id}", "user_id": user_id}
        self.profiles[user_id] = profile
        return profile

    def get_profile_by_user(self, user_id: str):
        if self.error:
            raise self.error
        return self.profiles.get(user_id)


@pytest.fixture()
def customers():
    return FakeCustomerClient()


@pytest.fixture()
def engine():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    yield eng
    eng.dispose()


@pytest.fixture()
def app(engine, customers):
    return build_app(engine=engine, customer_client=customers)


@pytest.fixture()
def client(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def open_account(client, customers):
    """Open an account for a user (creating the profile) and optionally fund it via a posting."""

    def _open(user_id: str, balance: str | None = None, account_type: str = "SAVINGS") -> str:
        customers.profiles.setdefault(user_id, {"customer_id": f"cust-{user_id}", "user_id": user_id})
        resp = client.post("/accounts", json={"account_type": account_type}, headers=auth(user_id))
        assert resp.status_code == 201, resp.text
        number = resp.json()["account_number"]
        if balance and Decimal(balance) != 0:
            r = client.post("/internal/postings", headers=INTERNAL, json={
                "operation_id": f"seed-{uuid.uuid4()}", "kind": "DEPOSIT",
                "entries": [{"account_number": number, "amount": balance}]})
            assert r.status_code == 200, r.text
        return number

    return _open
