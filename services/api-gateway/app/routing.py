"""Routing table (contract §5). First match wins."""
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Route:
    upstream: str          # logical service name (key of Settings.upstreams)
    timeout_key: str       # key of Settings.route_timeouts


def _prefix(name: str) -> re.Pattern:
    """Matches '/name', '/name/...'; never '/names-other'."""
    return re.compile(rf"^/{re.escape(name)}(/.*)?$")


BLOCKED = re.compile(r"^/internal(/.*)?$", re.IGNORECASE)

ROUTES: list[tuple[re.Pattern, Route]] = [
    (_prefix("auth"), Route("auth-service", "default")),
    (_prefix("customers"), Route("customer-service", "default")),
    (re.compile(r"^/accounts/[^/]+/statement/?$"), Route("transaction-service", "default")),
    (_prefix("accounts"), Route("account-service", "default")),
    (_prefix("transactions"), Route("transaction-service", "default")),
    (_prefix("notifications"), Route("notification-service", "default")),
    (_prefix("documents"), Route("document-service", "documents")),
    # Ingestion embeds every changed document synchronously: allow it far longer than a chat turn.
    (re.compile(r"^/ai/ingest/?$"), Route("ai-assistant-service", "ai_ingest")),
    (re.compile(r"^/ai/.+$"), Route("ai-assistant-service", "ai")),
]

# Routes reachable without a token: (method, path).
PUBLIC_ENDPOINTS = {("POST", "/auth/register"), ("POST", "/auth/login")}


def is_safe_path(path: str) -> bool:
    """Reject paths that an HTTP client or upstream could normalise into a different route
    (e.g. '/accounts/../internal/postings' -> '/internal/postings')."""
    if "\\" in path or "//" in path or "\x00" in path or not path.startswith("/"):
        return False
    return not any(seg in (".", "..") for seg in path.split("/"))


def is_blocked(path: str) -> bool:
    return bool(BLOCKED.match(path))


def resolve(path: str) -> Route | None:
    for pattern, route in ROUTES:
        if pattern.match(path):
            return route
    return None


def is_public(method: str, path: str) -> bool:
    return (method.upper(), path.rstrip("/") or "/") in PUBLIC_ENDPOINTS
