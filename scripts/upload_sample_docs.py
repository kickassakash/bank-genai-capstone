#!/usr/bin/env python3
"""Upload the Kestrel Bank sample policy documents through the API gateway (stdlib only).

Logs in as the admin user, uploads every top-level document in sample-docs/ (.pdf .docx .txt .md,
excluding README.md and FACTS.md) with POST /documents, prints a result table and optionally triggers
RAG ingestion with POST /ai/ingest.

Examples:
    python scripts/upload_sample_docs.py --env-file .env
    python scripts/upload_sample_docs.py --env-file .env --ingest
    python scripts/upload_sample_docs.py --env-file .env --include-demo --ingest
    python scripts/upload_sample_docs.py --only demo/fixed-deposit-and-locker-policy.pdf --ingest

Credentials come from ADMIN_USERNAME / ADMIN_PASSWORD (environment, or the --env-file). The password
is never printed.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DOCS = ROOT / "sample-docs"
ALLOWED = {".pdf", ".docx", ".txt", ".md"}
EXCLUDED = {"readme.md", "facts.md"}  # corpus documentation and eval ground truth - never ingest
CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".txt": "text/plain",
    ".md": "text/markdown",
}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status, self.code, self.message = status, code, message


# ----------------------------------------------------------------------------------- config
def load_env_file(path: Path) -> dict[str, str]:
    """Minimal .env parser: KEY=VALUE lines, '#' comments, optional quotes, optional 'export '."""
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        values[key] = value
    return values


def setting(name: str, env_file: dict[str, str], default: str | None = None) -> str | None:
    return os.environ.get(name) or env_file.get(name) or default


# ----------------------------------------------------------------------------------- HTTP
class Client:
    def __init__(self, base_url: str, timeout: float):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.token: str | None = None
        self.run_id = f"upload-{uuid.uuid4().hex[:12]}"

    def request(self, method: str, path: str, body: bytes | None = None, content_type: str | None = None,
                timeout: float | None = None) -> dict | None:
        headers = {"Accept": "application/json", "X-Correlation-ID": self.run_id}
        if content_type:
            headers["Content-Type"] = content_type
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.base_url + path, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                err = json.loads(raw)["error"]
                raise ApiError(exc.code, err.get("code", "ERROR"), err.get("message", ""))
            except (ValueError, KeyError, TypeError):
                raise ApiError(exc.code, "HTTP_ERROR", raw[:200].decode("utf-8", "replace"))
        except urllib.error.URLError as exc:
            raise ApiError(0, "CONNECTION_FAILED", f"cannot reach {self.base_url}: {exc.reason}")

    def post_json(self, path: str, payload: dict, timeout: float | None = None) -> dict | None:
        return self.request("POST", path, json.dumps(payload).encode(), "application/json", timeout)

    def login(self, username: str, password: str) -> dict:
        result = self.post_json("/auth/login", {"username": username, "password": password})
        self.token = result["access_token"]
        return result

    def upload(self, path: Path, name: str) -> dict:
        body, content_type = build_multipart(path, name)
        return self.request("POST", "/documents", body, content_type)


def build_multipart(path: Path, name: str) -> tuple[bytes, str]:
    """multipart/form-data body with the 'file' part and a 'name' form field."""
    boundary = f"----kestrel-{uuid.uuid4().hex}"
    ctype = CONTENT_TYPES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    parts = [
        f"--{boundary}\r\n".encode(),
        b'Content-Disposition: form-data; name="name"\r\n\r\n',
        name.encode(), b"\r\n",
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'.encode(),
        f"Content-Type: {ctype}\r\n\r\n".encode(),
        path.read_bytes(), b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ]
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


# ----------------------------------------------------------------------------------- main flow
def collect(docs_dir: Path, include_demo: bool, only: list[str]) -> list[Path]:
    if only:
        files = [(docs_dir / o) if not Path(o).is_absolute() else Path(o) for o in only]
        missing = [str(f) for f in files if not f.is_file()]
        if missing:
            raise SystemExit(f"File(s) not found: {', '.join(missing)}")
        return files
    folders = [docs_dir] + ([docs_dir / "demo"] if include_demo else [])
    files = []
    for folder in folders:
        if folder.is_dir():
            files += sorted(p for p in folder.iterdir()
                            if p.is_file() and p.suffix.lower() in ALLOWED and p.name.lower() not in EXCLUDED)
    return files


def print_table(rows: list[list[str]], headers: list[str]) -> None:
    widths = [max(len(str(r[i])) for r in rows + [headers]) for i in range(len(headers))]
    line = "  ".join("-" * w for w in widths)
    print("  ".join(h.ljust(w) for h, w in zip(headers, widths)))
    print(line)
    for r in rows:
        print("  ".join(str(v).ljust(w) for v, w in zip(r, widths)))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Upload Kestrel Bank sample documents via the API gateway.")
    ap.add_argument("--gateway", default=None, help="Gateway base URL (default $GATEWAY_URL or http://localhost:8080)")
    ap.add_argument("--env-file", type=Path, default=None, help="Read ADMIN_USERNAME / ADMIN_PASSWORD from this .env")
    ap.add_argument("--docs-dir", type=Path, default=DEFAULT_DOCS, help="Folder with the documents (default sample-docs/)")
    ap.add_argument("--include-demo", action="store_true", help="Also upload documents in sample-docs/demo/")
    ap.add_argument("--only", nargs="+", default=[], help="Upload only these files (relative to --docs-dir)")
    ap.add_argument("--ingest", action="store_true", help="Trigger POST /ai/ingest after uploading")
    ap.add_argument("--force", action="store_true", help="With --ingest: re-embed even unchanged documents")
    ap.add_argument("--timeout", type=float, default=60.0, help="HTTP timeout in seconds for uploads")
    ap.add_argument("--ingest-timeout", type=float, default=600.0, help="HTTP timeout in seconds for ingestion")
    args = ap.parse_args(argv)

    env_file: dict[str, str] = {}
    if args.env_file:
        if not args.env_file.is_file():
            print(f"error: env file not found: {args.env_file}", file=sys.stderr)
            return 2
        env_file = load_env_file(args.env_file)
    gateway = args.gateway or setting("GATEWAY_URL", env_file, "http://localhost:8080")
    username = setting("ADMIN_USERNAME", env_file, "admin")
    password = setting("ADMIN_PASSWORD", env_file)
    if not password or password.startswith("<"):
        print("error: ADMIN_PASSWORD is not set (export it or pass --env-file .env)", file=sys.stderr)
        return 2

    files = collect(args.docs_dir.resolve(), args.include_demo, args.only)
    if not files:
        print(f"No documents found in {args.docs_dir}", file=sys.stderr)
        return 1

    client = Client(gateway, args.timeout)
    print(f"Gateway: {client.base_url}   correlation id: {client.run_id}")
    try:
        who = client.login(username, password)
    except ApiError as exc:
        print(f"error: login failed for '{username}': {exc}", file=sys.stderr)
        return 1
    if who.get("role") != "ADMIN":
        print(f"error: user '{username}' is not an ADMIN (role {who.get('role')})", file=sys.stderr)
        return 1
    print(f"Logged in as {who.get('username')} (ADMIN)\n")

    rows, failures = [], 0
    for path in files:
        started = time.perf_counter()
        try:
            doc = client.upload(path, path.name)
            ms = round((time.perf_counter() - started) * 1000)
            rows.append([path.name, "OK", f"{doc['size']:,}", (doc.get("etag") or "")[:20],
                         (doc.get("sha256") or "")[:12], f"{ms} ms"])
        except ApiError as exc:
            failures += 1
            rows.append([path.name, f"FAILED {exc.status} {exc.code}", f"{path.stat().st_size:,}", "", "", exc.message[:60]])
    print_table(rows, ["document", "status", "bytes", "etag", "sha256", "time / error"])
    print(f"\n{len(files) - failures} uploaded, {failures} failed")

    if args.ingest:
        print("\nTriggering ingestion: POST /ai/ingest ...")
        payload = {"force": True} if args.force else {}
        try:
            report = client.post_json("/ai/ingest", payload, timeout=args.ingest_timeout)
        except ApiError as exc:
            print(f"error: ingestion failed: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(report, indent=2, ensure_ascii=False))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
