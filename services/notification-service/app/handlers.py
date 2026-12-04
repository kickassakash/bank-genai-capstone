"""Pure event -> notification translation (no I/O, easy to unit test).

Each builder returns the notifications ("drafts") one event produces. Privacy rules:
- a USER notification only ever contains that user's own balance, never the counterparty's;
- messages never contain passwords, tokens or unmasked free text from customers.
"""
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Callable

from app.models import AUDIENCE_ADMIN, AUDIENCE_USER


class MalformedEvent(ValueError):
    """The event is of a known type but is missing required data (goes to the DLQ after one retry)."""


@dataclass(frozen=True)
class Draft:
    audience: str
    user_id: str | None
    title: str
    message: str
    data: dict = field(default_factory=dict)


def _req(data: dict, *keys: str) -> list:
    missing = [k for k in keys if data.get(k) in (None, "")]
    if missing:
        raise MalformedEvent(f"event data missing required field(s): {', '.join(missing)}")
    return [data[k] for k in keys]


def money(value) -> str:
    """'1500' -> '1,500.00' (amounts travel as strings with 2 decimals)."""
    try:
        return f"{Decimal(str(value)):,.2f}"
    except (InvalidOperation, ValueError):
        raise MalformedEvent("amount is not a valid decimal")


def _currency(data: dict) -> str:
    return str(data.get("currency") or "INR")


def _transfer(data: dict) -> list[Draft]:
    from_acc, to_acc, from_user, to_user, amount = _req(
        data, "from_account", "to_account", "from_user_id", "to_user_id", "amount")
    cur, amt = _currency(data), money(amount)
    base = {"transaction_id": data.get("transaction_id"), "from_account": from_acc, "to_account": to_acc,
            "amount": str(amount), "currency": cur}
    from_bal, to_bal = data.get("from_balance_after"), data.get("to_balance_after")

    if str(from_user) == str(to_user):
        # Transfer between the customer's own accounts: one notification (the unique key is per recipient).
        msg = f"You moved {cur} {amt} from {from_acc} to {to_acc}."
        return [Draft(AUDIENCE_USER, str(from_user), "Transfer between your accounts", msg,
                      {**base, "from_balance_after": from_bal, "to_balance_after": to_bal})]

    sent = f"You sent {cur} {amt} to {to_acc}."
    if from_bal is not None:
        sent += f" Available balance in {from_acc}: {cur} {money(from_bal)}."
    received = f"You received {cur} {amt} from {from_acc}."
    if to_bal is not None:
        received += f" Available balance in {to_acc}: {cur} {money(to_bal)}."
    return [
        Draft(AUDIENCE_USER, str(from_user), "Money sent", sent, {**base, "balance_after": from_bal}),
        Draft(AUDIENCE_USER, str(to_user), "Money received", received, {**base, "balance_after": to_bal}),
    ]


def _cash(kind: str) -> Callable[[dict], list[Draft]]:
    def build(data: dict) -> list[Draft]:
        account, user_id, amount = _req(data, "account_number", "user_id", "amount")
        cur, amt = _currency(data), money(amount)
        if kind == "deposit":
            title, msg = "Deposit received", f"{cur} {amt} was deposited into {account}."
        else:
            title, msg = "Withdrawal completed", f"{cur} {amt} was withdrawn from {account}."
        bal = data.get("balance_after")
        if bal is not None:
            msg += f" Available balance: {cur} {money(bal)}."
        return [Draft(AUDIENCE_USER, str(user_id), title, msg,
                      {"transaction_id": data.get("transaction_id"), "account_number": account,
                       "amount": str(amount), "currency": cur, "balance_after": bal})]
    return build


def _login(data: dict) -> list[Draft]:
    (user_id,) = _req(data, "user_id")
    msg = ("A new sign-in to your Kestrel Bank account was recorded. "
           "If this wasn't you, change your password and contact support immediately.")
    return [Draft(AUDIENCE_USER, str(user_id), "New sign-in", msg,
                  {"username": data.get("username"), "role": data.get("role")})]


def _document(action: str) -> Callable[[dict], list[Draft]]:
    def build(data: dict) -> list[Draft]:
        (name,) = _req(data, "name")
        by = data.get("uploaded_by") or "an administrator"
        if action == "uploaded":
            size = data.get("size")
            size_txt = f" ({int(size) / 1024:,.1f} KB)" if isinstance(size, (int, float)) else ""
            title = "Policy document uploaded"
            msg = f"Document '{name}'{size_txt} was uploaded by {by}. Re-run ingestion to refresh the AI knowledge base."
        else:
            title = "Policy document deleted"
            msg = f"Document '{name}' was deleted. Re-run ingestion to remove it from the AI knowledge base."
        return [Draft(AUDIENCE_ADMIN, None, title, msg,
                      {"name": name, "blob_path": data.get("blob_path"), "size": data.get("size"),
                       "etag": data.get("etag"), "uploaded_by": data.get("uploaded_by")})]
    return build


def _escalation(data: dict) -> list[Draft]:
    escalation_id, user_id = _req(data, "escalation_id", "user_id")
    reason = str(data.get("reason") or "unspecified")[:200]
    question = str(data.get("question_masked") or "")[:300]  # already PII-masked by ai-assistant
    return [
        Draft(AUDIENCE_USER, str(user_id), "Your question was escalated",
              f"A human advisor will contact you about your recent question (reference {escalation_id}).",
              {"escalation_id": escalation_id}),
        Draft(AUDIENCE_ADMIN, None, "AI escalation requested",
              f"Escalation {escalation_id} needs a human advisor. Reason: {reason}.",
              {"escalation_id": escalation_id, "user_id": str(user_id), "reason": reason,
               "question_masked": question}),
    ]


BUILDERS: dict[str, Callable[[dict], list[Draft]]] = {
    "transaction.transfer.completed": _transfer,
    "transaction.deposit.completed": _cash("deposit"),
    "transaction.withdrawal.completed": _cash("withdrawal"),
    "user.login": _login,
    "document.uploaded": _document("uploaded"),
    "document.deleted": _document("deleted"),
    "ai.escalation.requested": _escalation,
}


def build_notifications(event: dict) -> list[Draft] | None:
    """Return the drafts for an event, or None if the event type is not handled."""
    builder = BUILDERS.get(str(event.get("event_type")))
    if builder is None:
        return None
    data = event.get("data")
    if not isinstance(data, dict):
        raise MalformedEvent("event data must be an object")
    return builder(data)
