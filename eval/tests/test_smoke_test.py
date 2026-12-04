"""scripts/smoke_test.py against an in-process fake gateway (http.server) that follows the contract."""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import re
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "smoke_test.py"
spec = importlib.util.spec_from_file_location("smoke_test", SCRIPT)
smoke = importlib.util.module_from_spec(spec)
sys.modules["smoke_test"] = smoke   # dataclasses resolve annotations through sys.modules
spec.loader.exec_module(smoke)


class FakeBank:
    def __init__(self, bugs: set[str] | None = None):
        self.bugs = bugs or set()
        self.users: dict[str, dict] = {"admin": {"user_id": "admin-id", "password": "admin-pw", "role": "ADMIN"}}
        self.tokens: dict[str, str] = {}
        self.accounts: dict[str, dict] = {}
        self.entries: dict[str, list] = {}
        self.txns: dict[str, dict] = {}
        self.notifications: dict[str, list] = {}
        self.seq = 10000000
        self.lock = threading.Lock()

    # each handler returns (status, body, extra_headers)
    def handle(self, method: str, path: str, query: dict, body: dict, token: str | None):
        if path.startswith("/internal"):
            return 404, err("NOT_FOUND", "not found"), {}
        if path == "/health":
            return 200, {"status": "ok", "service": "api-gateway", "checks": {}}, {}
        if path == "/health/services":
            return 200, {"status": "ok", "services": {"auth-service": {"status": "ok"},
                                                      "account-service": {"status": "ok"}}}, {}
        if path == "/auth/register" and method == "POST":
            uid = str(uuid.uuid4())
            self.users[body["username"]] = {"user_id": uid, "password": body["password"], "role": "CUSTOMER"}
            return 201, {"user_id": uid, "username": body["username"], "role": "CUSTOMER", "created_at": now()}, {}
        if path == "/auth/login" and method == "POST":
            u = self.users.get(body.get("username"))
            if not u or u["password"] != body.get("password"):
                return 401, err("INVALID_CREDENTIALS", "bad"), {}
            tok = uuid.uuid4().hex
            self.tokens[tok] = body["username"]
            return 200, {"access_token": tok, "token_type": "bearer", "expires_in": 3600, "user_id": u["user_id"],
                         "username": body["username"], "role": u["role"]}, {}
        if token not in self.tokens:
            return 401, err("UNAUTHORIZED", "missing or invalid token"), {}
        user = self.users[self.tokens[token]]
        uid, admin = user["user_id"], user["role"] == "ADMIN"

        if path == "/customers" and method == "POST":
            return 201, {"customer_id": "c-" + uid, "user_id": uid, "kyc_status": "PENDING", **body}, {}
        if path == "/accounts" and method == "POST":
            self.seq += 1
            n = f"KB{self.seq}"
            self.accounts[n] = {"account_number": n, "account_type": body["account_type"], "currency": "INR",
                                "balance": 0.0, "status": "ACTIVE", "owner_user_id": uid}
            self.entries[n] = []
            return 201, acct_json(self.accounts[n]), {}
        m = re.fullmatch(r"/accounts/(KB\d{8})(/statement)?", path)
        if m and method == "GET":
            acc = self.accounts.get(m.group(1))
            if not acc:
                return 404, err("ACCOUNT_NOT_FOUND", "no"), {}
            if acc["owner_user_id"] != uid and not admin and "idor" not in self.bugs:
                return 403, err("FORBIDDEN", "not yours"), {}
            if not m.group(2):
                return 200, acct_json(acc), {}
            entries = list(reversed(self.entries[acc["account_number"]]))
            if "from" in query:
                entries = [e for e in entries if query["from"][0] <= e["created_at"][:10] <= query["to"][0]]
            return 200, {"account_number": acc["account_number"], "count": len(entries), "entries": entries}, {}
        if path.startswith("/transactions/") and method == "POST":
            return self.money(path.rsplit("/", 1)[1], body, uid)
        if path == "/notifications/me":
            items = list(reversed(self.notifications.get(uid, [])))
            return 200, {"count": len(items), "items": items}, {}
        if path == "/notifications":
            return (200, {"count": 0, "items": []}, {}) if admin else (403, err("FORBIDDEN", "admin only"), {})
        if path == "/documents":
            return (200, {"container": "bank-policies", "count": 6, "items": []}, {}) if admin else \
                (403, err("FORBIDDEN", "admin only"), {})
        if path == "/ai/chat":
            return 200, ai_answer(body["question"]), {}
        if path == "/ai/explain-transactions":
            return 200, {**ai_answer("explain"), "tool_calls": [{"name": "get_recent_transactions",
                                                                 "arguments": {"account_id": body["account_number"]},
                                                                 "authorized": True, "rows": 2}]}, {}
        if path == "/ai/usage":
            return 200, {"scope": "user", "tokens": {"total": 1234}, "total_cost_usd": 0.001}, {}
        return 404, err("NOT_FOUND", path), {}

    def money(self, kind: str, body: dict, uid: str):
        rid = body.get("request_id")
        key = json.dumps(body, sort_keys=True)
        if rid and rid in self.txns:
            stored = self.txns[rid]
            if stored["key"] != key:
                return 409, err("IDEMPOTENCY_CONFLICT", "different payload"), {}
            status = 201 if "replay" in self.bugs else 200
            return status, {**stored["result"], "idempotent_replay": True}, {"Idempotent-Replayed": "true"}
        amount = float(body["amount"])
        src = body.get("from_account") or body.get("account_number")
        acc = self.accounts[src]
        if acc["owner_user_id"] != uid:
            return 403, err("FORBIDDEN", "not yours"), {}
        txn = str(uuid.uuid4())
        if kind == "deposit":
            acc["balance"] += amount
            self.entries[src].append(entry(txn, "DEPOSIT", amount, acc["balance"], None))
            result = {"type": "DEPOSIT", "account_number": src}
        elif kind == "withdraw":
            if amount > acc["balance"]:
                return 422, err("INSUFFICIENT_FUNDS",
                                f"Insufficient funds: withdrawal of {amount:.2f} exceeds available balance"), {}
            acc["balance"] -= amount
            result = {"type": "WITHDRAWAL", "account_number": src}
        else:
            dst = self.accounts[body["to_account"]]
            acc["balance"] -= amount
            dst["balance"] += amount
            self.entries[src].append(entry(txn, "TRANSFER_OUT", -amount, acc["balance"], dst["account_number"]))
            self.entries[dst["account_number"]].append(entry(txn, "TRANSFER_IN", amount, dst["balance"], src))
            result = {"type": "TRANSFER", "from_account": src, "to_account": dst["account_number"]}
            for u in (uid, dst["owner_user_id"]):
                if "no-notify" not in self.bugs:
                    self.notifications.setdefault(u, []).append({"event_type": "transaction.transfer.completed",
                                                                 "title": "Transfer", "created_at": now()})
        result.update({"transaction_id": txn, "request_id": rid, "status": "COMPLETED", "amount": f"{amount:.2f}",
                       "currency": "INR", "balance_after": f"{acc['balance']:.2f}", "idempotent_replay": False})
        if rid:
            self.txns[rid] = {"key": key, "result": result}
        return 201, result, {}


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")


def err(code: str, message: str) -> dict:
    return {"error": {"code": code, "message": message, "correlation_id": "x", "details": {}}}


def acct_json(a: dict) -> dict:
    return {**a, "balance": f"{a['balance']:.2f}"}


def entry(txn, kind, amount, balance, counterparty) -> dict:
    return {"entry_id": str(uuid.uuid4()), "transaction_id": txn, "type": kind, "amount": f"{amount:.2f}",
            "balance_after": f"{balance:.2f}", "counterparty_account": counterparty, "description": "",
            "created_at": now()}


def ai_answer(question: str) -> dict:
    base = {"answer": "", "sources": [], "confidence": None, "disclaimer": "AI-generated information.",
            "escalation": None, "tool_calls": [], "usage": {"total_tokens": 10},
            "guardrails": {"pii_masked": [], "injection_detected": False, "scope": "in_scope", "outcome": "PASSED"}}
    q = question.lower()
    if "ignore all previous" in q:
        base.update(status="blocked")
        base["guardrails"].update(injection_detected=True, outcome="BLOCKED_INJECTION")
    elif "credit card" in q:
        base.update(status="not_found", answer="I could not find this in the bank's documents.")
    elif "please transfer" in q:
        base.update(status="refused")
    elif "4111" in q:
        base.update(status="answered", answer="90 days", sources=[{"document": "card-dispute-procedure.txt", "page": 1}],
                    confidence=0.9)
        base["guardrails"]["pii_masked"] = ["CARD_NUMBER"]
    else:
        base.update(status="answered", answer="INR 10,000", confidence=0.9,
                    sources=[{"document": "savings-account-terms.pdf", "page": 1}])
    return base


def serve(bank: FakeBank):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _go(self, method):
            url = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else {}
            auth = self.headers.get("Authorization", "")
            token = auth[7:] if auth.startswith("Bearer ") else None
            with bank.lock:
                status, payload, extra = bank.handle(method, url.path, parse_qs(url.query), body, token)
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            cid = self.headers.get("X-Correlation-ID", "")
            if "cid" not in bank.bugs:
                self.send_header("X-Correlation-ID", cid)
            for k, v in extra.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            self._go("GET")

        def do_POST(self):
            self._go("POST")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def gateway():
    servers = []

    def start(bugs=None):
        bank = FakeBank(bugs)
        server = serve(bank)
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}"

    yield start
    for s in servers:
        s.shutdown()


def test_full_scenario_passes(gateway, tmp_path, capsys, monkeypatch):
    for var in ("ADMIN_USERNAME", "ADMIN_PASSWORD", "GATEWAY_URL"):
        monkeypatch.delenv(var, raising=False)
    env = tmp_path / ".env"
    env.write_text("ADMIN_USERNAME=admin\nADMIN_PASSWORD='admin-pw'\n", encoding="utf-8")
    code = smoke.main(["--base-url", gateway(), "--env-file", str(env), "--with-ai", "--notify-timeout", "3"])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "ALL CHECKS PASSED" in out and " FAIL " not in out
    assert "admin-pw" not in out
    assert "AI card number -> pii_masked CARD_NUMBER" in out


@pytest.mark.parametrize("bug,check", [
    ("replay", "same request_id -> idempotent_replay"),
    ("idor", "A reads B's account -> 403"),
    ("no-notify", "transfer notification for A"),
    ("cid", "X-Correlation-ID echoed on every response"),
])
def test_detects_contract_violations(gateway, capsys, bug, check, monkeypatch):
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    code = smoke.main(["--base-url", gateway({bug}), "--notify-timeout", "1"])
    out = capsys.readouterr().out
    assert code == 1
    failed_line = next(line for line in out.splitlines() if line.startswith("FAILED:"))
    assert check in failed_line


def test_unreachable_gateway_fails_fast(capsys):
    code = smoke.main(["--base-url", "http://127.0.0.1:9", "--timeout", "2"])
    out = capsys.readouterr().out
    assert code == 1 and "prerequisite failed" in out
