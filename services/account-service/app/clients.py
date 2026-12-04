"""Outgoing calls to other services."""
from urllib.parse import quote

from app.common.errors import APIError
from app.common.http import ServiceClient


class CustomerClient:
    """customer-service internal API (X-Internal-Token)."""

    def __init__(self, base_url: str, timeout: float = 5.0):
        self._http = ServiceClient("customer-service", base_url, timeout)

    def get_profile_by_user(self, user_id: str) -> dict | None:
        """Customer profile for a user, or None when the user has not created one yet."""
        try:
            return self._http.get(f"/internal/customers/by-user/{quote(user_id, safe='')}", internal=True)
        except APIError as exc:
            if exc.status_code == 404:
                return None
            raise

    def close(self) -> None:
        self._http.close()
