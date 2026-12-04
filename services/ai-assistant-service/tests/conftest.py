"""Test fixtures: everything runs in-process without Docker or network.

* Postgres  -> SQLite in-memory (StaticPool)
* Qdrant    -> qdrant-client local in-memory mode (":memory:")
* Azure OpenAI -> ``FakeOpenAI`` (scripted chat responses, deterministic bag-of-words embeddings)
* document/account/transaction services -> ``FakeServiceClient`` routing tables
"""
import os

os.environ.setdefault("JWT_SECRET", "test-secret-test-secret-test-secret-0123456789")
os.environ.setdefault("INTERNAL_SERVICE_TOKEN", "internal-test-token")
os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("LOG_LEVEL", "WARNING")

import copy  # noqa: E402
import datetime as dt  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import math  # noqa: E402
import re  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402
from pathlib import Path  # noqa: E402
from types import SimpleNamespace as NS  # noqa: E402

import httpx  # noqa: E402
import jwt  # noqa: E402
import openai  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from qdrant_client import QdrantClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.common.errors import APIError  # noqa: E402
from app.config import Settings  # noqa: E402

PROMPTS_DIR = str(Path(__file__).resolve().parents[3] / "prompts")
DIMS = 64
CUSTOMER_ID = "11111111-1111-1111-1111-111111111111"
OTHER_ID = "22222222-2222-2222-2222-222222222222"
ADMIN_ID = "99999999-9999-9999-9999-999999999999"


# ------------------------------------------------------------------ auth helpers
def make_token(user_id=CUSTOMER_ID, role="CUSTOMER", username="alice") -> str:
    now = int(time.time())
    return jwt.encode({"sub": user_id, "username": username, "role": role, "iat": now, "exp": now + 3600,
                       "iss": "kestrel-auth", "jti": str(uuid.uuid4())}, os.environ["JWT_SECRET"], algorithm="HS256")


def auth(user_id=CUSTOMER_ID, role="CUSTOMER", username="alice") -> dict:
    return {"Authorization": f"Bearer {make_token(user_id, role, username)}"}


# ------------------------------------------------------------------ fake Azure OpenAI
_STOPWORDS = {"the", "and", "for", "what", "are", "how", "much", "per", "this", "that", "with", "from", "document",
              "page", "does", "you", "your", "can", "who", "which", "will", "when", "there", "any"}


def embed_text(text: str, dims: int = DIMS) -> list[float]:
    """Deterministic bag-of-words embedding: shared words => higher cosine similarity."""
    vec = [0.0] * dims
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        if len(word) < 3 or word in _STOPWORDS:
            continue
        idx = int(hashlib.md5(word.encode()).hexdigest(), 16) % dims
        vec[idx] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec] if any(vec) else [1.0 / math.sqrt(dims)] * dims


def chat_response(content=None, tool_calls=None, finish_reason="stop", prompt_tokens=100, completion_tokens=20,
                  reasoning_tokens=0):
    calls = [NS(id=tc.get("id", f"call_{i}"), type="function",
                function=NS(name=tc["name"], arguments=json.dumps(tc.get("arguments", {}))))
             for i, tc in enumerate(tool_calls or [])]
    message = NS(role="assistant", content=content, tool_calls=calls or None)
    usage = NS(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
               total_tokens=prompt_tokens + completion_tokens,
               completion_tokens_details=NS(reasoning_tokens=reasoning_tokens), prompt_tokens_details=None)
    return NS(choices=[NS(index=0, finish_reason="tool_calls" if calls else finish_reason, message=message)],
              usage=usage, model="gpt-6.1-terra")


def answer_json(answer, sources=(), confidence=0.9) -> str:
    return json.dumps({"answer": answer, "sources": [{"document": d, "page": p} for d, p in sources],
                       "confidence": confidence})


_REQ = httpx.Request("POST", "https://example.openai.azure.com/openai/v1/chat/completions")


def rate_limit_error(retry_after: str | None = "2"):
    headers = {"retry-after": retry_after} if retry_after else {}
    resp = httpx.Response(429, headers=headers, request=_REQ)
    return openai.RateLimitError("Too many requests", response=resp, body={"code": "429", "message": "slow down"})


def timeout_error():
    return openai.APITimeoutError(request=_REQ)


def server_error(status=503):
    return openai.InternalServerError("unavailable", response=httpx.Response(status, request=_REQ), body=None)


def content_filter_error():
    body = {"code": "content_filter", "message": "filtered",
            "innererror": {"code": "ResponsibleAIPolicyViolation", "content_filter_result": {"violence": {"filtered": True}}}}
    return openai.BadRequestError("filtered", response=httpx.Response(400, request=_REQ), body=body)


def auth_error():
    return openai.AuthenticationError("bad key", response=httpx.Response(401, request=_REQ), body={"code": "401"})


class _Completions:
    def __init__(self, owner):
        self.owner = owner

    def create(self, **kwargs):
        self.owner.chat_calls.append(copy.deepcopy(kwargs))  # the service mutates its message list
        if not self.owner.chat_script:
            raise AssertionError("unexpected chat call: no scripted response left")
        item = self.owner.chat_script.pop(0)
        if callable(item) and not isinstance(item, NS):
            item = item(kwargs)
        if isinstance(item, Exception):
            raise item
        return item


class _Embeddings:
    def __init__(self, owner):
        self.owner = owner

    def create(self, model, input):
        self.owner.embed_calls.append(list(input))
        if self.owner.embed_errors:
            raise self.owner.embed_errors.pop(0)
        data = [NS(index=i, embedding=embed_text(t)) for i, t in enumerate(input)]
        tokens = sum(len(t.split()) for t in input)
        return NS(data=data, usage=NS(prompt_tokens=tokens, total_tokens=tokens), model=model)


class FakeOpenAI:
    def __init__(self):
        self.chat_script: list = []
        self.chat_calls: list[dict] = []
        self.embed_calls: list[list[str]] = []
        self.embed_errors: list = []
        self.chat = NS(completions=_Completions(self))
        self.embeddings = _Embeddings(self)

    def script(self, *items):
        self.chat_script.extend(items)
        return self


# ------------------------------------------------------------------ fake downstream services
class FakeServiceClient:
    """Routes GET paths to handlers: {path_or_regex: callable(params, kwargs) -> json | raise APIError}."""

    def __init__(self, routes: dict | None = None):
        self.routes = routes or {}
        self.calls: list[tuple[str, dict]] = []

    def get(self, path, **kwargs):
        self.calls.append((path, kwargs))
        for pattern, handler in self.routes.items():
            m = re.fullmatch(pattern, path)
            if m:
                return handler(m, kwargs)
        raise APIError(404, "NOT_FOUND", f"no route for {path}")

    def close(self):
        pass


class FakeDocumentStore:
    """In-memory document-service: name -> bytes."""

    def __init__(self):
        self.docs: dict[str, dict] = {}
        self.fetches: list[str] = []

    def put(self, name, data: bytes, include_sha=True):
        sha = hashlib.sha256(data).hexdigest()
        etag = '"0x' + sha[:12] + '"'
        self.docs[name] = {"name": name, "blob_path": name, "size": len(data), "content_type": "text/plain",
                           "etag": etag, "sha256": sha if include_sha else None, "data": data,
                           "uploaded_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                           "last_modified": dt.datetime.now(dt.timezone.utc).isoformat()}

    def client(self) -> FakeServiceClient:
        def listing(m, kw):
            assert kw.get("internal") is True
            return {"container": "bank-policies", "count": len(self.docs),
                    "items": [{k: v for k, v in d.items() if k != "data"} for d in self.docs.values()]}

        def content(m, kw):
            assert kw.get("internal") is True and kw.get("raw") is True
            name = m.group(1)
            if name not in self.docs:
                raise APIError(404, "DOCUMENT_NOT_FOUND", "not found")
            self.fetches.append(name)
            d = self.docs[name]
            return NS(content=d["data"], headers={"etag": d["etag"], "content-type": d["content_type"]})

        return FakeServiceClient({r"/internal/documents": listing, r"/internal/documents/([^/]+)/content": content})


ACCOUNTS = {
    "KB10000001": {"account_number": "KB10000001", "account_type": "SAVINGS", "currency": "INR", "balance": "5000.00",
                   "status": "ACTIVE", "customer_id": "c1", "owner_user_id": CUSTOMER_ID,
                   "created_at": "2026-01-01T00:00:00Z"},
    "KB10000005": {"account_number": "KB10000005", "account_type": "CURRENT", "currency": "INR", "balance": "100.00",
                   "status": "ACTIVE", "customer_id": "c1", "owner_user_id": CUSTOMER_ID,
                   "created_at": "2026-03-01T00:00:00Z"},
    "KB10000002": {"account_number": "KB10000002", "account_type": "SAVINGS", "currency": "INR", "balance": "9999.00",
                   "status": "ACTIVE", "customer_id": "c2", "owner_user_id": OTHER_ID,
                   "created_at": "2026-01-02T00:00:00Z"},
}

STATEMENT_ENTRIES = [
    {"entry_id": "e3", "transaction_id": "t3", "type": "TRANSFER_OUT", "amount": "-1500.00", "balance_after": "5000.00",
     "counterparty_account": "KB10000002", "description": "Rent to landlord, call 9876543210",
     "created_at": "2026-12-03T10:00:00Z"},
    {"entry_id": "e2", "transaction_id": "t2", "type": "WITHDRAWAL", "amount": "-500.00", "balance_after": "6500.00",
     "counterparty_account": None, "description": "ATM", "created_at": "2026-12-02T10:00:00Z"},
    {"entry_id": "e1", "transaction_id": "t1", "type": "DEPOSIT", "amount": "7000.00", "balance_after": "7000.00",
     "counterparty_account": None, "description": "Salary", "created_at": "2026-12-01T10:00:00Z"},
]


def account_client() -> FakeServiceClient:
    def get_one(m, kw):
        assert kw.get("internal") is True
        if m.group(1) not in ACCOUNTS:
            raise APIError(404, "ACCOUNT_NOT_FOUND", "Account not found")
        return ACCOUNTS[m.group(1)]

    def list_owned(m, kw):
        owner = kw["params"]["owner_user_id"]
        return [a for a in ACCOUNTS.values() if a["owner_user_id"] == owner]

    return FakeServiceClient({r"/internal/accounts/(KB\d{8})": get_one, r"/internal/accounts": list_owned})


def transaction_client() -> FakeServiceClient:
    def statement(m, kw):
        token = kw.get("token")
        claims = jwt.decode(token, os.environ["JWT_SECRET"], algorithms=["HS256"], issuer="kestrel-auth")
        if ACCOUNTS[m.group(1)]["owner_user_id"] != claims["sub"]:
            raise APIError(403, "FORBIDDEN", "not your account")
        limit = kw["params"]["limit"]
        entries = STATEMENT_ENTRIES[:limit]
        return {"account_number": m.group(1), "from": None, "to": None, "count": len(entries), "entries": entries}

    return FakeServiceClient({r"/accounts/(KB\d{8})/statement": statement})


class FakePublisher:
    def __init__(self, fail=False):
        self.events = []
        self.fail = fail

    def publish(self, event, routing_key=None):
        if self.fail:
            raise RuntimeError("broker down")
        self.events.append(event)

    def healthy(self):
        return True

    def close(self):
        pass


# ------------------------------------------------------------------ fixtures
def make_settings(**overrides) -> Settings:
    base = dict(
        database_url="sqlite://", qdrant_url="http://unused", prompts_dir=PROMPTS_DIR,
        azure_endpoint="https://example.openai.azure.com/openai/v1", azure_api_key="test-key",
        chat_deployment="gpt-6.1-terra", embedding_deployment="text-embedding-3-large", embedding_dimensions=DIMS,
        llm_max_retries=3, llm_backoff_base_seconds=0.5, similarity_threshold=0.3, top_k=4,
        chunk_size_tokens=120, chunk_overlap_tokens=20, temperature=0.2, top_p=1.0, max_output_tokens=500,
        rate_limit_per_minute=1000, admin_rate_limit_per_minute=1000, low_confidence_threshold=0.5,
    )
    base.update(overrides)
    return Settings(**base)


@pytest.fixture
def engine():
    return create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)


@pytest.fixture
def fake_llm():
    return FakeOpenAI()


@pytest.fixture
def docstore():
    store = FakeDocumentStore()
    store.put("fees-and-charges.txt",
              b"ATM withdrawal charges: the first 5 ATM withdrawals per month are free. Each additional ATM "
              b"withdrawal costs INR 21.\fNEFT transfer charges: NEFT transfers made online are free of charge.")
    store.put("savings-account.txt",
              b"Savings account minimum balance: the Classic savings account requires an average monthly "
              b"balance of INR 5,000. A penalty of INR 150 applies if the minimum balance is not maintained.")
    return store


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def make_ctx(engine, fake_llm, docstore, sleeps):
    from app.container import build_context

    created = {}

    def _make(**setting_overrides):
        settings = make_settings(**setting_overrides)
        publisher = FakePublisher()
        ctx = build_context(settings, engine=engine, qdrant=QdrantClient(":memory:"), llm_sdk=fake_llm,
                            document_client=docstore.client(), account_client=account_client(),
                            transaction_client=transaction_client(), publisher=publisher, llm_sleep=sleeps.append)
        created["ctx"] = ctx
        return ctx

    return _make


@pytest.fixture
def client_factory(make_ctx):
    from app.main import create_application

    clients = []

    def _factory(ingest=True, **setting_overrides):
        holder = {}

        def builder():
            holder["ctx"] = make_ctx(**setting_overrides)
            return holder["ctx"]

        app = create_application(builder)
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        ctx = holder["ctx"]
        if ingest:
            ctx.ingestion.run(triggered_by="test")
        return client, ctx

    yield _factory
    for c in clients:
        c.__exit__(None, None, None)
