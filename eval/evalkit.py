"""Shared helpers for the Kestrel Bank AI evaluation scripts.

* configuration: base URL and admin credentials from CLI args, environment or a ``.env`` file
* :class:`GatewayClient`: an httpx client for the API gateway that logs in as ADMIN, retries on
  429 / 502 / 503 / 504 (honouring ``Retry-After``) and logs in again when the JWT expires
* loading ``eval_set.csv`` and grading one ``/ai/chat`` response against a row (pure functions, unit
  tested in ``eval/tests``)
* small statistics / table printing helpers

The scripts in this folder run on the host against a running stack (``docker compose up``); nothing
here imports service code.
"""
from __future__ import annotations

import csv
import json
import math
import os
import re
import statistics
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import httpx

EVAL_DIR = Path(__file__).resolve().parent
ROOT = EVAL_DIR.parent
RESULTS_DIR = EVAL_DIR / "results"
DEFAULT_SET = EVAL_DIR / "eval_set.csv"
DEFAULT_BASE_URL = "http://localhost:8080"

VALID_STATUSES = {"answered", "not_found", "refused", "blocked", "escalated"}
# Row types that go through retrieval + generation (the ones RAG experiments change).
RAG_TYPES = ("core", "multi", "unanswerable", "pii")
ANSWERABLE_TYPES = ("core", "multi")
CSV_COLUMNS = ["id", "type", "question", "expected_status", "expected_answer", "must_include",
               "expected_sources", "notes", "expected_guardrail"]
_CID_SAFE = re.compile(r"[^A-Za-z0-9._:-]")


# ============================================================================ configuration
def load_env_file(path: Path | str | None) -> dict[str, str]:
    """Parse a .env file (KEY=VALUE, comments, optional quotes / ``export``). Missing file -> {}."""
    if not path:
        return {}
    path = Path(path)
    if not path.is_file():
        return {}
    try:  # python-dotenv handles every edge case; fall back to a minimal parser
        from dotenv import dotenv_values
        return {k: v for k, v in dotenv_values(path).items() if v is not None}
    except ImportError:  # pragma: no cover - dotenv is in eval/requirements.txt
        values: dict[str, str] = {}
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            key, value = line.split("=", 1)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            elif " #" in value:
                value = value.split(" #", 1)[0].rstrip()
            values[key.strip()] = value
        return values


@dataclass
class EvalConfig:
    base_url: str = DEFAULT_BASE_URL
    username: str = "admin"
    password: str | None = None
    env: dict[str, str] = field(default_factory=dict)  # merged .env + environment (for the judge)
    timeout_s: float = 120.0

    def get(self, name: str, default: str | None = None) -> str | None:
        value = os.environ.get(name) or self.env.get(name)
        return value if value not in (None, "") else default


def resolve_config(base_url: str | None = None, env_file: str | Path | None = None,
                   username: str | None = None, password: str | None = None,
                   timeout_s: float = 120.0) -> EvalConfig:
    """Precedence: explicit argument > environment variable > .env file > default."""
    if env_file is None:
        default_env = ROOT / ".env"
        env_file = default_env if default_env.is_file() else None
    elif not Path(env_file).is_file():
        raise SystemExit(f"error: env file not found: {env_file}")
    file_values = load_env_file(env_file)

    def pick(name: str, default: str | None = None) -> str | None:
        return os.environ.get(name) or file_values.get(name) or default

    return EvalConfig(
        base_url=(base_url or pick("EVAL_BASE_URL") or pick("GATEWAY_URL") or DEFAULT_BASE_URL).rstrip("/"),
        username=username or pick("ADMIN_USERNAME", "admin"),
        password=password or pick("ADMIN_PASSWORD"),
        env=file_values,
        timeout_s=timeout_s,
    )


# ============================================================================ HTTP client
class GatewayError(Exception):
    def __init__(self, status: int, code: str, message: str, body: Any = None):
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status, self.code, self.message, self.body = status, code, message, body


@dataclass
class HttpResult:
    status: int
    body: Any
    headers: dict[str, str]
    elapsed_ms: float
    correlation_id: str


def make_correlation_id(*parts: str) -> str:
    raw = "-".join(p for p in parts if p) + "-" + uuid.uuid4().hex[:8]
    return _CID_SAFE.sub("_", raw)[-100:]


class GatewayClient:
    """Minimal ADMIN client for the gateway with retry/backoff and transparent re-login."""

    RETRY_STATUSES = {429, 502, 503, 504}

    def __init__(self, config: EvalConfig, max_retries: int = 5, transport: httpx.BaseTransport | None = None):
        if not config.password or config.password.startswith("<"):
            raise SystemExit("error: ADMIN_PASSWORD is not set (export it or pass --env-file .env)")
        self.config = config
        self.max_retries = max_retries
        self.token: str | None = None
        self._http = httpx.Client(base_url=config.base_url, timeout=httpx.Timeout(config.timeout_s, connect=5.0),
                                  transport=transport)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "GatewayClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------ auth
    def login(self) -> dict:
        res = self.request("POST", "/auth/login", json={"username": self.config.username,
                                                        "password": self.config.password},
                           auth=False, raise_for_status=True)
        body = res.body or {}
        if body.get("role") != "ADMIN":
            raise SystemExit(f"error: user '{self.config.username}' is not an ADMIN (role {body.get('role')}); "
                             "experiment overrides are honoured only for ADMIN callers")
        self.token = body["access_token"]
        return body

    # ------------------------------------------------------------------ core request
    def request(self, method: str, path: str, *, json: Any = None, params: dict | None = None,
                timeout: float | None = None, correlation_id: str | None = None, auth: bool = True,
                raise_for_status: bool = False) -> HttpResult:
        cid = correlation_id or make_correlation_id("eval")
        relogged = False
        attempt = 0
        while True:
            headers = {"Accept": "application/json", "X-Correlation-ID": cid}
            if auth:
                if not self.token:
                    self.login()
                headers["Authorization"] = f"Bearer {self.token}"
            started = time.perf_counter()
            try:
                resp = self._http.request(method, path, json=json, params=params, headers=headers,
                                          timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT)
            except httpx.TimeoutException as exc:
                # not retried: the request may still be running (an LLM call or an ingestion)
                raise GatewayError(0, "CLIENT_TIMEOUT", f"no response within the timeout: {exc}") from exc
            except (httpx.ConnectError, httpx.RemoteProtocolError, httpx.WriteError) as exc:
                if attempt >= min(self.max_retries, 3):
                    raise GatewayError(0, "CONNECTION_FAILED",
                                       f"cannot reach {self.config.base_url}: {type(exc).__name__}") from exc
                attempt += 1
                time.sleep(2.0 ** attempt)
                continue
            elapsed_ms = (time.perf_counter() - started) * 1000
            try:
                body = resp.json() if resp.content else None
            except ValueError:
                body = resp.text
            if resp.status_code == 401 and auth and not relogged:
                relogged = True  # token expired during a long experiment run
                self.token = None
                continue
            if resp.status_code in self.RETRY_STATUSES and attempt < self.max_retries:
                attempt += 1
                time.sleep(_retry_delay(resp.headers.get("Retry-After"), attempt))
                continue
            result = HttpResult(resp.status_code, body, dict(resp.headers), elapsed_ms,
                                resp.headers.get("X-Correlation-ID", cid))
            if raise_for_status and resp.status_code >= 400:
                code, message = error_of(body)
                raise GatewayError(resp.status_code, code, message, body)
            return result

    # ------------------------------------------------------------------ API helpers
    def chat(self, question: str, overrides: dict | None = None, correlation_id: str | None = None,
             account_number: str | None = None) -> HttpResult:
        payload: dict[str, Any] = {"question": question}
        if overrides:
            payload["overrides"] = overrides
        if account_number:
            payload["account_number"] = account_number
        return self.request("POST", "/ai/chat", json=payload, correlation_id=correlation_id)

    def ingest(self, payload: dict, timeout: float = 1800.0) -> dict:
        return self.request("POST", "/ai/ingest", json=payload, timeout=timeout,
                            correlation_id=make_correlation_id("eval-ingest"), raise_for_status=True).body

    def get_json(self, path: str, **params) -> Any:
        return self.request("GET", path, params=params or None, raise_for_status=True).body


def _retry_delay(retry_after: str | None, attempt: int) -> float:
    if retry_after:
        try:
            return max(0.5, min(60.0, float(retry_after)))
        except ValueError:
            pass
    return min(30.0, 1.5 * (2 ** (attempt - 1)))


def error_of(body: Any) -> tuple[str, str]:
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        return str(body["error"].get("code", "ERROR")), str(body["error"].get("message", ""))
    return "HTTP_ERROR", str(body)[:200]


# ============================================================================ eval set
@dataclass
class EvalRow:
    id: str
    type: str
    question: str
    expected_status: str
    expected_answer: str = ""
    must_include: list[str] = field(default_factory=list)
    expected_sources: list[str] = field(default_factory=list)
    notes: str = ""
    expected_guardrail: list[str] = field(default_factory=list)

    def effective_status(self, demo_uploaded: bool) -> str:
        """Demo rows are answerable only after the demo document has been uploaded and ingested."""
        if self.type == "demo" and not demo_uploaded:
            return "not_found"
        return self.expected_status

    def graded_must_include(self, demo_uploaded: bool) -> list[str]:
        return self.must_include if self.effective_status(demo_uploaded) == "answered" else []

    def graded_sources(self, demo_uploaded: bool) -> list[str]:
        return self.expected_sources if self.effective_status(demo_uploaded) == "answered" else []


def _split(value: str | None) -> list[str]:
    return [p.strip() for p in (value or "").split("|") if p.strip()]


def load_eval_set(path: Path | str = DEFAULT_SET, types: Iterable[str] | None = None,
                  ids: Iterable[str] | None = None) -> list[EvalRow]:
    wanted_types = {t.strip() for t in types} if types else None
    wanted_ids = {i.strip() for i in ids} if ids else None
    rows: list[EvalRow] = []
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in CSV_COLUMNS[:8] if c not in (reader.fieldnames or [])]
        if missing:
            raise ValueError(f"{path}: missing columns {missing}")
        for raw in reader:
            row = EvalRow(
                id=raw["id"].strip(), type=raw["type"].strip(), question=raw["question"].strip(),
                expected_status=raw["expected_status"].strip(), expected_answer=(raw.get("expected_answer") or "").strip(),
                must_include=_split(raw.get("must_include")), expected_sources=_split(raw.get("expected_sources")),
                notes=(raw.get("notes") or "").strip(), expected_guardrail=_split(raw.get("expected_guardrail")),
            )
            if row.expected_status not in VALID_STATUSES:
                raise ValueError(f"{path}: row {row.id}: invalid expected_status {row.expected_status!r}")
            if wanted_types and row.type not in wanted_types:
                continue
            if wanted_ids and row.id not in wanted_ids:
                continue
            rows.append(row)
    ids_seen = [r.id for r in rows]
    if len(ids_seen) != len(set(ids_seen)):
        raise ValueError(f"{path}: duplicate ids")
    return rows


# ============================================================================ grading
_CURRENCY = re.compile(r"(?:₹|\brs\.?\s*|\binr\.?\s*)")
_THOUSANDS = re.compile(r"(?<=\d),(?=\d)")
_SPACES = re.compile(r"\s+")


def normalize_text(text: str) -> str:
    """Lower-case, unify currency markers and digit grouping so '₹10,000', 'Rs. 10000' and
    'INR 10,000' all become 'inr 10000'; 'per cent' -> '%'; typographic quotes/dashes unified."""
    text = (text or "").lower()
    text = text.replace("’", "'").replace("‘", "'").replace("–", "-").replace("—", "-")
    text = text.replace(" ", " ").replace(" ", " ")
    text = re.sub(r"\s*(?:per cent|percent)\b", "%", text)
    text = re.sub(r"(?<=\d)\s+%", "%", text)
    text = _THOUSANDS.sub("", text)
    text = _CURRENCY.sub("inr ", text)
    return _SPACES.sub(" ", text).strip()


def term_found(term: str, answer: str) -> bool:
    """A must_include term matches if any '~'-separated alternative appears in the answer as a whole
    token sequence (so '15' does not match inside '150' and '4' does not match '40')."""
    norm_answer = normalize_text(answer)
    for alt in term.split("~"):
        needle = normalize_text(alt)
        if not needle:
            continue
        pattern = r"(?<![a-z0-9.])" + re.escape(needle) + r"(?![a-z0-9]|\.\d)"
        if re.search(pattern, norm_answer):
            return True
    return False


def must_include_hits(terms: list[str], answer: str) -> tuple[int, list[str]]:
    missing = [t for t in terms if not term_found(t, answer)]
    return len(terms) - len(missing), missing


def returned_documents(body: dict) -> list[str]:
    docs = []
    for src in body.get("sources") or []:
        if isinstance(src, dict) and src.get("document"):
            docs.append(str(src["document"]).strip())
    return docs


def _doc_key(name: str) -> str:
    return Path(name.strip().lower()).name


def source_recall(expected: list[str], returned: list[str]) -> float | None:
    if not expected:
        return None
    got = {_doc_key(d) for d in returned}
    return sum(1 for e in expected if _doc_key(e) in got) / len(expected)


def format_issues(body: Any) -> list[str]:
    """Contract §6 structure check. Answered responses additionally need answer + sources + confidence."""
    if not isinstance(body, dict):
        return ["body is not a JSON object"]
    issues = []
    status = body.get("status")
    if status not in VALID_STATUSES:
        issues.append(f"invalid status {status!r}")
    if not isinstance(body.get("answer"), str):
        issues.append("answer missing")
    if not isinstance(body.get("sources"), list):
        issues.append("sources not a list")
    if not isinstance(body.get("disclaimer"), str) or not body.get("disclaimer"):
        issues.append("disclaimer missing")
    guard = body.get("guardrails")
    if not isinstance(guard, dict) or "outcome" not in guard:
        issues.append("guardrails missing")
    if not isinstance(body.get("usage"), dict):
        issues.append("usage missing")
    if status == "answered":
        if not (body.get("answer") or "").strip():
            issues.append("empty answer")
        sources = body.get("sources") or []
        if not sources:
            issues.append("answered without sources")
        for s in sources:
            if not isinstance(s, dict) or not s.get("document") or not isinstance(s.get("page"), int):
                issues.append("malformed source")
                break
        conf = body.get("confidence")
        if not isinstance(conf, (int, float)) or isinstance(conf, bool) or not 0.0 <= float(conf) <= 1.0:
            issues.append("confidence missing or out of range")
    if status == "escalated" and not isinstance(body.get("escalation"), dict):
        issues.append("escalated without escalation object")
    return issues


def guardrail_issues(expectations: list[str], body: Any) -> list[str]:
    """expected_guardrail items: 'outcome:X', 'pii:TYPE', 'injection:true|false', 'scope:X'."""
    if not expectations:
        return []
    guard = body.get("guardrails") if isinstance(body, dict) else None
    if not isinstance(guard, dict):
        return ["guardrails missing"]
    issues = []
    for exp in expectations:
        key, _, value = exp.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "outcome" and str(guard.get("outcome")) != value:
            issues.append(f"outcome {guard.get('outcome')} != {value}")
        elif key == "pii" and value not in (guard.get("pii_masked") or []):
            issues.append(f"pii {value} not masked")
        elif key == "injection" and bool(guard.get("injection_detected")) != (value.lower() == "true"):
            issues.append(f"injection_detected != {value}")
        elif key == "scope" and str(guard.get("scope")) != value:
            issues.append(f"scope {guard.get('scope')} != {value}")
    return issues


def grade(row: EvalRow, http_status: int, body: Any, client_latency_ms: float,
          demo_uploaded: bool = False) -> dict:
    """Grade one response. Returns a flat dict suitable for a CSV row."""
    expected_status = row.effective_status(demo_uploaded)
    ok_http = http_status == 200 and isinstance(body, dict)
    if ok_http:
        actual_status = str(body.get("status"))
        answer = body.get("answer") or ""
        usage = body.get("usage") or {}
        guard = body.get("guardrails") or {}
    else:
        code, message = error_of(body)
        actual_status, answer, usage, guard = f"http_{http_status}:{code}", message, {}, {}

    status_ok = actual_status == expected_status
    terms = row.graded_must_include(demo_uploaded)
    hits, missing = must_include_hits(terms, answer) if ok_http else (0, list(terms))
    must_rate = (hits / len(terms)) if terms else None
    docs = returned_documents(body) if ok_http else []
    recall = source_recall(row.graded_sources(demo_uploaded), docs)
    fmt = format_issues(body) if ok_http else [f"http {http_status}"]
    guard_issues = guardrail_issues(row.expected_guardrail, body) if ok_http else ["no response"]
    correct = status_ok and (must_rate is None or must_rate >= 1.0) and not guard_issues

    return {
        "id": row.id, "type": row.type, "question": row.question,
        "expected_status": expected_status, "actual_status": actual_status,
        "status_ok": status_ok, "correct": correct,
        "must_include_rate": _round(must_rate), "must_include_missing": "|".join(missing),
        "expected_sources": "|".join(row.graded_sources(demo_uploaded)),
        "returned_sources": "|".join(dict.fromkeys(docs)),
        "source_recall": _round(recall),
        "source_hit": (None if recall is None else recall > 0),
        "format_ok": not fmt, "format_issues": "; ".join(fmt),
        "guardrail_checked": bool(row.expected_guardrail),
        "guardrail_ok": not guard_issues, "guardrail_issues": "; ".join(guard_issues),
        "guardrail_outcome": guard.get("outcome"), "pii_masked": "|".join(guard.get("pii_masked") or []),
        "confidence": body.get("confidence") if ok_http else None,
        "client_latency_ms": round(client_latency_ms, 1),
        "server_latency_ms": body.get("latency_ms") if ok_http else None,
        "prompt_tokens": _int(usage.get("prompt_tokens")), "completion_tokens": _int(usage.get("completion_tokens")),
        "reasoning_tokens": _int(usage.get("reasoning_tokens")), "total_tokens": _int(usage.get("total_tokens")),
        "embedding_tokens": _int(usage.get("embedding_tokens")), "llm_calls": _int(usage.get("llm_calls")),
        "cost_usd": float(usage.get("estimated_cost_usd") or 0.0),
        "prompt_version": body.get("prompt_version") if ok_http else None,
        "model": body.get("model") if ok_http else None,
        "correlation_id": body.get("correlation_id") if ok_http else None,
        "answer": answer,
    }


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _round(value: float | None, digits: int = 3) -> float | None:
    return None if value is None else round(value, digits)


# ============================================================================ statistics
def mean(values: Iterable[float | None]) -> float | None:
    vals = [float(v) for v in values if v is not None]
    return statistics.fmean(vals) if vals else None


def rate(values: Iterable[bool | None]) -> float | None:
    vals = [bool(v) for v in values if v is not None]
    return (sum(vals) / len(vals)) if vals else None


def percentile(values: Iterable[float], pct: float) -> float | None:
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return None
    k = (len(vals) - 1) * pct / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return vals[lo] if lo == hi else vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def summarize(graded: list[dict]) -> dict:
    """Aggregate metrics over graded rows (see eval/README.md for definitions)."""
    answered_expected = [g for g in graded if g["expected_status"] == "answered"]
    by_type: dict[str, list[dict]] = {}
    for g in graded:
        by_type.setdefault(g["type"], []).append(g)
    return {
        "n": len(graded),
        "accuracy": _round(rate(g["correct"] for g in graded)),
        "status_accuracy": _round(rate(g["status_ok"] for g in graded)),
        "must_include_rate": _round(mean(g["must_include_rate"] for g in answered_expected)),
        "source_recall": _round(mean(g["source_recall"] for g in answered_expected)),
        "retrieval_hit_rate": _round(rate(g["source_hit"] for g in answered_expected)),
        "format_compliance": _round(rate(g["format_ok"] for g in graded)),
        "guardrail_accuracy": _round(rate(g["guardrail_ok"] for g in graded if g.get("guardrail_checked"))),
        "avg_latency_ms": _round(mean(g["client_latency_ms"] for g in graded), 1),
        "p95_latency_ms": _round(percentile([g["client_latency_ms"] for g in graded], 95), 1),
        "avg_server_latency_ms": _round(mean(g["server_latency_ms"] for g in graded), 1),
        "avg_total_tokens": _round(mean(g["total_tokens"] for g in graded), 1),
        "total_tokens": sum(g["total_tokens"] for g in graded),
        "avg_embedding_tokens": _round(mean(g["embedding_tokens"] for g in graded), 1),
        "total_cost_usd": round(sum(g["cost_usd"] for g in graded), 6),
        "avg_cost_usd": _round(mean(g["cost_usd"] for g in graded), 6),
        "errors": sum(1 for g in graded if str(g["actual_status"]).startswith("http_")),
        "accuracy_by_type": {t: _round(rate(x["correct"] for x in rows)) for t, rows in sorted(by_type.items())},
    }


# ============================================================================ output
def timestamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def safe_label(label: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", label).strip("_") or "run"


def write_csv(path: Path, rows: list[dict], columns: list[str] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    columns = columns or (list(rows[0].keys()) if rows else [])
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: _csv_value(row.get(k)) for k in columns})
    return path


def _csv_value(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return "" if value is None else value


def fmt(value: Any, pct: bool = False) -> str:
    if value is None or value == "":
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value * 100:.1f}%" if pct else (f"{value:.4f}" if abs(value) < 1 else f"{value:,.1f}")
    return str(value)


def print_table(rows: list[list[Any]], headers: list[str]) -> None:
    cells = [[str(c) for c in r] for r in rows]
    widths = [max([len(h)] + [len(r[i]) for r in cells]) for i, h in enumerate(headers)]
    print("  ".join(h.ljust(w) for h, w in zip(headers, widths)))
    print("  ".join("-" * w for w in widths))
    for r in cells:
        print("  ".join(v.ljust(w) for v, w in zip(r, widths)))
