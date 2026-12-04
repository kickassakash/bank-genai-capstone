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
os.environ.setdefault("ACCOUNT_SERVICE_URL", "http://account-service.invalid:8000")
os.environ.setdefault("RABBITMQ_URL", "amqp://guest:guest@rabbitmq.invalid:5672/%2F")
os.environ.setdefault("LOG_LEVEL", "WARNING")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jwt  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.common.errors import APIError  # noqa: E402
from app.main import build_app  # noqa: E402


def make_token(user_id: str, role: str = "CUSTOMER") -> str:
    now = datetime.datetime.now(datetime.timezone.utc)
    claims = {"sub": user_id, "username": user_id, "role": role, "iss": "kestrel-auth",
              "iat": now, "exp": now + datetime.timedelta(minutes=30), "jti": str(uuid.uuid4())}
    return jwt.encode(claims, os.environ["JWT_SECRET"], algorithm="HS256")


def auth(user_id: str, role: str = "CUSTOMER") -> dict:
    return {"Authorization": f"Bearer {make_token(user_id, role)}"}


class FakeAccountService:
    """In-process account-service implementing the postings contract (atomic, final outcome per operation_id)."""

    def __init__(self):
        self.accounts: dict[str, dict] = {}
        self.postings: dict[str, tuple[str, object]] = {}   # operation_id -> ("OK", result) | ("ERR", APIError)
        self.posting_calls: list[str] = []
        self.fail_next: APIError | None = None        # raised before anything is applied
        self.lose_next_response: bool = False         # apply, then behave like a timeout
        self._seq = 10000001

    def open(self, owner: str, balance: str = "0.00", status: str = "ACTIVE") -> str:
        number = f"KB{self._seq:08d}"
        self._seq += 1
        self.accounts[number] = {"account_number": number, "owner_user_id": owner, "currency": "INR",
                                 "balance": Decimal(balance), "status": status}
        return number

    def balance(self, number: str) -> str:
        return f"{self.accounts[number]['balance']:.2f}"

    # --- client interface -------------------------------------------------
    def get_account(self, number: str) -> dict:
        acct = self.accounts.get(number)
        if acct is None:
            raise APIError(404, "ACCOUNT_NOT_FOUND", f"Account {number} was not found")
        return {**acct, "balance": f"{acct['balance']:.2f}"}

    def post_posting(self, operation_id: str, kind: str, entries: list[dict]) -> dict:
        self.posting_calls.append(operation_id)
        if self.fail_next is not None:
            err, self.fail_next = self.fail_next, None
            raise err
        if operation_id in self.postings:
            state, value = self.postings[operation_id]
            if state == "ERR":
                raise value
            return {**value, "replayed": True}
        try:
            result = self._apply(operation_id, kind, entries)
        except APIError as err:
            self.postings[operation_id] = ("ERR", err)
            raise
        self.postings[operation_id] = ("OK", result)
        if self.lose_next_response:
            self.lose_next_response = False
            raise APIError(504, "DOWNSTREAM_TIMEOUT", "account-service did not respond in time")
        return {**result, "replayed": False}

    def _apply(self, operation_id, kind, entries):
        new = {}
        for e in sorted(entries, key=lambda x: x["account_number"]):
            acct = self.accounts.get(e["account_number"])
            if acct is None:
                raise APIError(404, "ACCOUNT_NOT_FOUND", "Account not found")
            if acct["status"] != "ACTIVE":
                raise APIError(409, "ACCOUNT_NOT_ACTIVE", "Account is not active")
        for e in entries:
            acct = self.accounts[e["account_number"]]
            after = acct["balance"] + Decimal(e["amount"])
            if after < 0:
                raise APIError(422, "INSUFFICIENT_FUNDS",
                               f"Insufficient funds: debit exceeds available balance of {acct['balance']:.2f}",
                               {"available_balance": f"{acct['balance']:.2f}"})
            new[e["account_number"]] = after
        for number, after in new.items():
            self.accounts[number]["balance"] = after
        return {"operation_id": operation_id, "kind": kind,
                "balances": [{"account_number": e["account_number"], "balance_after": f"{new[e['account_number']]:.2f}"}
                             for e in entries],
                "posted_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}


class FakePublisher:
    def __init__(self):
        self.published: list[tuple[str, dict]] = []
        self.fail = False

    def publish(self, event: dict, routing_key: str | None = None) -> None:
        if self.fail:
            raise RuntimeError("publish failed: broker unreachable")
        self.published.append((routing_key or event["event_type"], event))

    def healthy(self) -> bool:
        return not self.fail

    def close(self) -> None:
        pass


@pytest.fixture()
def accounts():
    return FakeAccountService()


@pytest.fixture()
def publisher():
    return FakePublisher()


@pytest.fixture()
def engine():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    yield eng
    eng.dispose()


@pytest.fixture()
def app(engine, accounts, publisher):
    return build_app(engine=engine, account_client=accounts, publisher=publisher, start_relay=False)


@pytest.fixture()
def client(app):
    with TestClient(app) as c:
        yield c
