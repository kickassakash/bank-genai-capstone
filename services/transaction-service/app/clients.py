"""account-service internal API client."""
from urllib.parse import quote

from app.common.http import ServiceClient


class AccountClient:
    def __init__(self, base_url: str, timeout: float = 5.0):
        self._http = ServiceClient("account-service", base_url, timeout)

    def get_account(self, account_number: str) -> dict:
        """Account JSON; raises APIError 404 ACCOUNT_NOT_FOUND for an unknown number."""
        return self._http.get(f"/internal/accounts/{quote(account_number, safe='')}", internal=True)

    def post_posting(self, operation_id: str, kind: str, entries: list[dict]) -> dict:
        """Apply entries atomically. Idempotent on operation_id, so it is always safe to call again."""
        return self._http.post("/internal/postings", internal=True,
                               json={"operation_id": operation_id, "kind": kind, "entries": entries})

    def close(self) -> None:
        self._http.close()
