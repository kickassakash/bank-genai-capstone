"""Typed wrappers around the downstream services this service calls (via common ServiceClient)."""
from __future__ import annotations

from urllib.parse import quote

from app.common.http import ServiceClient


def _items(payload) -> list[dict]:
    """Accept either a bare JSON list or an envelope such as {"items": [...]} / {"accounts": [...]}."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("items", "accounts", "documents", "data"):
            if isinstance(payload.get(key), list):
                return payload[key]
    return []


class DocumentServiceSource:
    """document-service owns the Blob container; ingestion reads it through these internal endpoints."""

    def __init__(self, client: ServiceClient, download_timeout: float = 30.0):
        self.client = client
        self.download_timeout = download_timeout

    def list_documents(self) -> list[dict]:
        return _items(self.client.get("/internal/documents", internal=True))

    def fetch(self, name: str) -> tuple[bytes, dict]:
        resp = self.client.get(f"/internal/documents/{quote(name, safe='')}/content", internal=True, raw=True,
                               timeout=self.download_timeout)
        return resp.content, {"etag": resp.headers.get("etag"), "content_type": resp.headers.get("content-type")}


class AccountDirectory:
    """account-service internal lookups used for ownership checks."""

    def __init__(self, client: ServiceClient):
        self.client = client

    def get_account(self, account_number: str) -> dict:
        return self.client.get(f"/internal/accounts/{quote(account_number, safe='')}", internal=True)

    def list_owned(self, user_id: str) -> list[dict]:
        accounts = _items(self.client.get("/internal/accounts", internal=True, params={"owner_user_id": user_id}))
        # Defence in depth: never trust the filter blindly.
        return [a for a in accounts if str(a.get("owner_user_id")) == str(user_id)]


class StatementClient:
    """transaction-service statement, called with the CALLER's JWT so it enforces ownership again."""

    def __init__(self, client: ServiceClient):
        self.client = client

    def recent(self, account_number: str, limit: int, token: str) -> dict:
        return self.client.get(f"/accounts/{quote(account_number, safe='')}/statement", token=token,
                               params={"limit": limit})
