"""Function calling: tool schemas exposed to the model and their server-side execution.

The model can only *request* ``get_recent_transactions``; this service decides whether to run it:
1. account ownership is verified with account-service (``owner_user_id == caller``); if not owned the
   model receives ``FORBIDDEN: account not owned by the caller`` and the trace records authorized=false;
2. the statement is fetched from transaction-service with the CALLER's JWT (double enforcement);
3. results are minimised before they reach the model: counterparty account numbers are masked
   (KB****0002) and descriptions are PII-masked.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field

from app.clients import AccountDirectory, StatementClient
from app.common.errors import APIError
from app.common.logging import log_fields
from app.common.security import CurrentUser
from app.guardrails.output import mask_account_number
from app.guardrails.pii import mask_pii
from app.llm.client import ToolCall

log = logging.getLogger("tools")

GET_RECENT_TRANSACTIONS = "get_recent_transactions"
MAX_TOOL_LIMIT = 20
_ACCOUNT_RE = re.compile(r"^KB\d{8}$")

TOOL_DEFINITIONS = [{
    "type": "function",
    "function": {
        "name": GET_RECENT_TRANSACTIONS,
        "description": ("Get the signed-in customer's most recent transactions (newest first) for one of "
                        "their own Kestrel Bank accounts."),
        "parameters": {
            "type": "object",
            "properties": {
                "account_id": {"type": "string",
                               "description": "Account number such as KB10000001. Omit to use the customer's "
                                              "primary account."},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_TOOL_LIMIT,
                          "description": "Number of transactions to return (1-20, default 3)."},
            },
            "required": [],
            "additionalProperties": False,
        },
    },
}]


@dataclass
class ToolOutcome:
    content: str                      # JSON string returned to the model as the tool message
    trace: dict                       # entry for the response/audit "tool_calls" list
    account_number: str | None = None
    rows: list[dict] = field(default_factory=list)

    @property
    def authorized(self) -> bool:
        return bool(self.trace.get("authorized"))


def _error(name: str, arguments: dict, code: str, message: str, authorized: bool) -> ToolOutcome:
    trace = {"name": name, "arguments": arguments, "authorized": authorized, "rows": 0, "error": code}
    return ToolOutcome(content=json.dumps({"error": f"{code}: {message}"}), trace=trace)


class ToolExecutor:
    def __init__(self, accounts: AccountDirectory, statements: StatementClient, default_limit: int = 3):
        self.accounts = accounts
        self.statements = statements
        self.default_limit = default_limit

    def execute(self, call: ToolCall, user: CurrentUser) -> ToolOutcome:
        args = call.parsed_arguments()
        if call.name != GET_RECENT_TRANSACTIONS:
            return _error(call.name, args, "UNKNOWN_TOOL", f"tool {call.name!r} is not available", False)
        return self.get_recent_transactions(user, args.get("account_id"), args.get("limit"))

    def get_recent_transactions(self, user: CurrentUser, account_id, limit) -> ToolOutcome:
        try:
            limit = int(limit) if limit is not None else self.default_limit
        except (TypeError, ValueError):
            limit = self.default_limit
        limit = max(1, min(MAX_TOOL_LIMIT, limit))
        account_id = str(account_id).strip().upper() if account_id else None
        arguments = {"account_id": account_id, "limit": limit}
        name = GET_RECENT_TRANSACTIONS

        try:
            if account_id is None:
                owned = sorted(self.accounts.list_owned(user.user_id),
                               key=lambda a: (str(a.get("created_at", "")), str(a.get("account_number", ""))))
                if not owned:
                    return _error(name, arguments, "NOT_FOUND", "the customer has no accounts", True)
                account = owned[0]
                account_id = str(account["account_number"]).upper()
                arguments["account_id"] = account_id
                arguments["defaulted_to_primary_account"] = True
            else:
                if not _ACCOUNT_RE.match(account_id):
                    return _error(name, arguments, "INVALID_ARGUMENT", "account_id must look like KB12345678", False)
                try:
                    account = self.accounts.get_account(account_id)
                except APIError as exc:
                    if exc.status_code == 404:
                        # Same answer as "not owned": do not reveal whether someone else's account exists.
                        return self._denied(user, arguments)
                    raise
                if str(account.get("owner_user_id")) != str(user.user_id):
                    return self._denied(user, arguments)

            statement = self.statements.recent(account_id, limit, user.token)
        except APIError as exc:
            log_fields(log, "tool downstream error", logging.WARNING, tool=name, code=exc.code, status=exc.status_code)
            return _error(name, arguments, "UPSTREAM_ERROR", "transactions could not be retrieved right now", True)

        rows = [self._minimise(e) for e in (statement.get("entries") or [])[:limit]]
        payload = {"account_number": account_id, "account_type": account.get("account_type"),
                   "currency": account.get("currency", "INR"), "current_balance": account.get("balance"),
                   "count": len(rows), "transactions": rows}
        trace = {"name": name, "arguments": arguments, "authorized": True, "rows": len(rows), "error": None}
        log_fields(log, "tool executed", tool=name, authorized=True, rows=len(rows), limit=limit)
        return ToolOutcome(content=json.dumps(payload, default=str), trace=trace, account_number=account_id, rows=rows)

    @staticmethod
    def _denied(user: CurrentUser, arguments: dict) -> ToolOutcome:
        log_fields(log, "tool call denied: account not owned by caller", logging.WARNING,
                   tool=GET_RECENT_TRANSACTIONS, user_id=user.user_id, account_id=arguments.get("account_id"))
        return _error(GET_RECENT_TRANSACTIONS, arguments, "FORBIDDEN", "account not owned by the caller", False)

    @staticmethod
    def _minimise(entry: dict) -> dict:
        counterparty = entry.get("counterparty_account")
        description = entry.get("description")
        return {
            "date": entry.get("created_at"),
            "type": entry.get("type"),
            "amount": entry.get("amount"),
            "balance_after": entry.get("balance_after"),
            "counterparty": mask_account_number(counterparty) if counterparty else None,
            "description": mask_pii(description).text if description else None,
        }
