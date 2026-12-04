"""Transaction orchestration: idempotent, crash-safe money movement on top of account-service postings.

State machine per request_id:

    (none) --insert--> PENDING --postings OK--> COMPLETED   (+ ledger entries + outbox event, one DB tx)
                          |------business error--> FAILED   (422 / 404 / 409 / 400 from account-service)
                          '------timeout/unavailable--> stays PENDING (client retry resumes it)

- The posting operation_id is the transaction_id, stored in the PENDING row, so every retry re-sends the
  *same* operation to account-service, which applies it at most once and replays its final outcome.
- A repeat with the same request_id and the same payload (incl. the caller) returns the stored result
  (idempotent_replay=true); a different payload -> 409 IDEMPOTENCY_CONFLICT.
- State transitions lock the transaction row and only ever leave PENDING once.
"""
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.clients import AccountClient
from app.common.errors import APIError
from app.common.events import make_event
from app.common.logging import log_fields
from app.common.security import CurrentUser
from app.config import SERVICE_NAME
from app.models import (COMPLETED, DEPOSIT, FAILED, PENDING, TRANSFER, WITHDRAWAL, LedgerEntry, OutboxEvent,
                        Transaction)
from app.money import fmt_money, iso, utcnow

log = logging.getLogger("transactions")

# account-service answers that are final for an operation (it stores and replays them).
DEFINITIVE_FAILURE_STATUSES = {400, 404, 409, 422}
REPLAY_HEADERS = {"Idempotent-Replayed": "true"}
EVENT_TYPES = {DEPOSIT: "transaction.deposit.completed", WITHDRAWAL: "transaction.withdrawal.completed",
               TRANSFER: "transaction.transfer.completed"}


@dataclass(frozen=True)
class Intent:
    """What the caller asked for, normalised."""

    type: str
    request_id: str
    amount: Decimal
    description: str | None = None
    account_number: str | None = None
    from_account: str | None = None
    to_account: str | None = None

    @property
    def primary_account(self) -> str:
        return self.from_account if self.type == TRANSFER else self.account_number

    def request_hash(self, user_id: str) -> str:
        """sha256 of the canonical payload. The caller is part of it, so another user's reuse conflicts."""
        canonical = {"type": self.type, "user_id": user_id, "amount": fmt_money(self.amount),
                     "account_number": self.account_number, "from_account": self.from_account,
                     "to_account": self.to_account, "description": self.description}
        return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class Outcome:
    body: dict
    replay: bool


class TransactionService:
    def __init__(self, session_factory: sessionmaker, accounts: AccountClient):
        self._factory = session_factory
        self._accounts = accounts

    # ------------------------------------------------------------------ money movement

    def execute(self, user: CurrentUser, intent: Intent) -> Outcome:
        if intent.type == TRANSFER and intent.from_account == intent.to_account:
            raise APIError(400, "SAME_ACCOUNT", "Source and destination accounts must be different")
        request_hash = intent.request_hash(user.user_id)

        txn = self._load_by_request(intent.request_id)
        created = False
        if txn is None:
            counterparty_user_id = self._authorize(user, intent)
            txn, created = self._insert_pending(user, intent, request_hash, counterparty_user_id)
        if not created:
            if txn.request_hash != request_hash:
                raise APIError(409, "IDEMPOTENCY_CONFLICT",
                               "request_id was already used with a different payload",
                               {"request_id": intent.request_id})
            if txn.status != PENDING:
                return self._replay(txn)
            log_fields(log, "resuming pending transaction", transaction_id=txn.transaction_id,
                       request_id=txn.request_id, type=txn.type)
        return self._settle(txn)

    def _authorize(self, user: CurrentUser, intent: Intent) -> str | None:
        """Caller must own the deposit/withdrawal account or the transfer's from_account.

        Returns the counterparty's user id (transfer destination owner) for events and access checks.
        """
        account = self._accounts.get_account(intent.primary_account)
        if account.get("owner_user_id") != user.user_id:
            log_fields(log, "transaction refused: account not owned", level=logging.WARNING,
                       user_id=user.user_id, type=intent.type)
            raise APIError(403, "FORBIDDEN", "You can only move money from or into your own accounts")
        if intent.type != TRANSFER:
            return None
        destination = self._accounts.get_account(intent.to_account)
        if destination.get("currency") != account.get("currency"):
            raise APIError(400, "CURRENCY_MISMATCH", "Both accounts must use the same currency")
        return destination.get("owner_user_id")

    def _insert_pending(self, user: CurrentUser, intent: Intent, request_hash: str,
                        counterparty_user_id: str | None) -> tuple[Transaction, bool]:
        txn = Transaction(
            transaction_id=str(uuid.uuid4()), request_id=intent.request_id, type=intent.type, status=PENDING,
            account_number=intent.account_number, from_account=intent.from_account, to_account=intent.to_account,
            amount=intent.amount, currency="INR", description=intent.description, request_hash=request_hash,
            owner_user_id=user.user_id, counterparty_user_id=counterparty_user_id, created_at=utcnow())
        try:
            with self._factory() as session, session.begin():
                session.add(txn)
            return txn, True
        except IntegrityError:
            # A concurrent request with the same request_id inserted first: treat ours as a repeat of it.
            existing = self._load_by_request(intent.request_id)
            if existing is None:
                raise
            return existing, False

    def _settle(self, txn: Transaction) -> Outcome:
        try:
            response = self._accounts.post_posting(txn.transaction_id, txn.type, _posting_entries(txn))
        except APIError as err:
            if err.status_code in DEFINITIVE_FAILURE_STATUSES:
                final = self._mark_failed(txn.transaction_id, err)
                if final.status == COMPLETED:  # a concurrent resume completed it first
                    return Outcome(to_result(final, replay=False), replay=False)
                raise _failure_error(final, replay=False)
            log_fields(log, "transaction left pending", level=logging.WARNING, transaction_id=txn.transaction_id,
                       request_id=txn.request_id, downstream_status=err.status_code, downstream_code=err.code)
            raise _pending_error(txn, err)
        final = self._mark_completed(txn.transaction_id, response)
        return Outcome(to_result(final, replay=False), replay=False)

    def _mark_completed(self, transaction_id: str, posting: dict) -> Transaction:
        balances = {b["account_number"]: Decimal(str(b["balance_after"])) for b in posting["balances"]}
        posted_at = _parse_ts(posting.get("posted_at")) or utcnow()
        with self._factory() as session, session.begin():
            txn = _lock(session, transaction_id)
            if txn.status != PENDING:
                if txn.status == FAILED:  # cannot happen while postings replay final outcomes
                    log_fields(log, "posting succeeded for a FAILED transaction", level=logging.ERROR,
                               transaction_id=transaction_id)
                return txn
            txn.status = COMPLETED
            txn.completed_at = utcnow()
            txn.balance_after = balances[txn.primary_account]
            session.add_all(_ledger_entries(txn, balances, posted_at))
            event = _completion_event(txn, balances)
            session.add(OutboxEvent(event_id=event["event_id"], event_type=event["event_type"], payload=event,
                                    created_at=utcnow()))
        log_fields(log, "transaction completed", transaction_id=txn.transaction_id, request_id=txn.request_id,
                   type=txn.type, amount=fmt_money(txn.amount), replayed_posting=bool(posting.get("replayed")))
        return txn

    def _mark_failed(self, transaction_id: str, err: APIError) -> Transaction:
        with self._factory() as session, session.begin():
            txn = _lock(session, transaction_id)
            if txn.status != PENDING:
                return txn
            txn.status = FAILED
            txn.completed_at = utcnow()
            txn.failure_code = err.code
            txn.failure_status = err.status_code
            txn.failure_message = _failure_message(txn, err)[:300]
        log_fields(log, "transaction failed", level=logging.WARNING, transaction_id=txn.transaction_id,
                   request_id=txn.request_id, type=txn.type, code=txn.failure_code)
        return txn

    def _replay(self, txn: Transaction) -> Outcome:
        log_fields(log, "idempotent replay", transaction_id=txn.transaction_id, request_id=txn.request_id,
                   status=txn.status)
        if txn.status == FAILED:
            raise _failure_error(txn, replay=True)
        return Outcome(to_result(txn, replay=True), replay=True)

    def _load_by_request(self, request_id: str) -> Transaction | None:
        with self._factory() as session:
            return session.execute(select(Transaction).where(Transaction.request_id == request_id)).scalar_one_or_none()

    # ------------------------------------------------------------------ queries

    def get_transaction(self, user: CurrentUser, transaction_id: str) -> dict:
        try:
            transaction_id = str(uuid.UUID(transaction_id))
        except ValueError:
            raise APIError(404, "TRANSACTION_NOT_FOUND", "Transaction was not found") from None
        with self._factory() as session:
            txn = session.get(Transaction, transaction_id)
            if txn is None:
                raise APIError(404, "TRANSACTION_NOT_FOUND", "Transaction was not found")
            if user.is_admin or txn.owner_user_id == user.user_id:
                return to_result(txn, replay=False)
            if txn.counterparty_user_id == user.user_id:
                # The recipient sees their own account's balance, never the sender's.
                own = session.execute(select(LedgerEntry.balance_after).where(
                    LedgerEntry.transaction_id == txn.transaction_id,
                    LedgerEntry.account_number == txn.to_account)).scalar_one_or_none()
                return to_result(txn, replay=False, balance_after=own, hide_balance=own is None)
        raise APIError(403, "FORBIDDEN", "You are not a participant in this transaction")

    def statement(self, user: CurrentUser, account_number: str, date_from: date | None, date_to: date | None,
                  limit: int) -> dict:
        if date_from and date_to and date_from > date_to:
            raise APIError(400, "INVALID_DATE_RANGE", "'from' must be on or before 'to'")
        account = self._accounts.get_account(account_number)
        if not user.is_admin and account.get("owner_user_id") != user.user_id:
            raise APIError(403, "FORBIDDEN", "You do not have access to this account")
        stmt = select(LedgerEntry).where(LedgerEntry.account_number == account_number)
        if date_from:
            stmt = stmt.where(LedgerEntry.created_at >= datetime.combine(date_from, time.min, timezone.utc))
        if date_to:
            stmt = stmt.where(LedgerEntry.created_at < datetime.combine(date_to + timedelta(days=1), time.min,
                                                                         timezone.utc))
        stmt = stmt.order_by(LedgerEntry.created_at.desc(), LedgerEntry.entry_id.desc()).limit(limit)
        with self._factory() as session:
            entries = [_entry_dict(e) for e in session.execute(stmt).scalars()]
        return {"account_number": account_number,
                "from": date_from.isoformat() if date_from else None,
                "to": date_to.isoformat() if date_to else None,
                "count": len(entries), "entries": entries}


# ---------------------------------------------------------------------- helpers

def to_result(txn: Transaction, *, replay: bool, balance_after: Decimal | None = None,
              hide_balance: bool = False) -> dict:
    body = {"transaction_id": txn.transaction_id, "request_id": txn.request_id, "type": txn.type,
            "status": txn.status}
    if txn.type == TRANSFER:
        body.update(from_account=txn.from_account, to_account=txn.to_account)
    else:
        body["account_number"] = txn.account_number
    balance = None if hide_balance else (balance_after if balance_after is not None else txn.balance_after)
    body.update(amount=fmt_money(txn.amount), currency=txn.currency, balance_after=fmt_money(balance),
                description=txn.description, created_at=iso(txn.created_at), completed_at=iso(txn.completed_at),
                idempotent_replay=replay)
    if txn.status == FAILED:
        body["failure"] = {"code": txn.failure_code, "message": txn.failure_message}
    return body


def _posting_entries(txn: Transaction) -> list[dict]:
    amount = fmt_money(txn.amount)
    if txn.type == DEPOSIT:
        return [{"account_number": txn.account_number, "amount": amount}]
    if txn.type == WITHDRAWAL:
        return [{"account_number": txn.account_number, "amount": f"-{amount}"}]
    return [{"account_number": txn.from_account, "amount": f"-{amount}"},
            {"account_number": txn.to_account, "amount": amount}]


def _ledger_entries(txn: Transaction, balances: dict[str, Decimal], posted_at: datetime) -> list[LedgerEntry]:
    def entry(account, kind, amount, counterparty, default_description):
        return LedgerEntry(transaction_id=txn.transaction_id, account_number=account, type=kind, amount=amount,
                           balance_after=balances[account], counterparty_account=counterparty,
                           description=txn.description or default_description, created_at=posted_at)

    if txn.type == DEPOSIT:
        return [entry(txn.account_number, "DEPOSIT", txn.amount, None, "Deposit")]
    if txn.type == WITHDRAWAL:
        return [entry(txn.account_number, "WITHDRAWAL", -txn.amount, None, "Withdrawal")]
    return [entry(txn.from_account, "TRANSFER_OUT", -txn.amount, txn.to_account, f"Transfer to {txn.to_account}"),
            entry(txn.to_account, "TRANSFER_IN", txn.amount, txn.from_account, f"Transfer from {txn.from_account}")]


def _completion_event(txn: Transaction, balances: dict[str, Decimal]) -> dict:
    common = {"transaction_id": txn.transaction_id, "request_id": txn.request_id,
              "amount": fmt_money(txn.amount), "currency": txn.currency}
    if txn.type == TRANSFER:
        data = {**common, "from_account": txn.from_account, "to_account": txn.to_account,
                "from_user_id": txn.owner_user_id, "to_user_id": txn.counterparty_user_id,
                "from_balance_after": fmt_money(balances[txn.from_account]),
                "to_balance_after": fmt_money(balances[txn.to_account])}
    else:
        data = {**common, "account_number": txn.account_number, "user_id": txn.owner_user_id,
                "balance_after": fmt_money(balances[txn.account_number])}
    return make_event(EVENT_TYPES[txn.type], data, source=SERVICE_NAME, event_id=str(uuid.uuid4()))


def _failure_message(txn: Transaction, err: APIError) -> str:
    if err.code == "INSUFFICIENT_FUNDS":
        verb = {WITHDRAWAL: "withdrawal", TRANSFER: "transfer"}.get(txn.type, "debit")
        return f"Insufficient funds: {verb} of {fmt_money(txn.amount)} exceeds available balance"
    return err.message or err.code


def _failure_error(txn: Transaction, *, replay: bool) -> APIError:
    return APIError(txn.failure_status or 422, txn.failure_code or "TRANSACTION_FAILED", txn.failure_message or "",
                    {"transaction_id": txn.transaction_id, "request_id": txn.request_id, "status": FAILED,
                     "idempotent_replay": replay},
                    headers=REPLAY_HEADERS if replay else None)


def _pending_error(txn: Transaction, err: APIError) -> APIError:
    status, code = (err.status_code, err.code) if err.status_code in (503, 504) else (502, "DOWNSTREAM_ERROR")
    return APIError(status, code,
                    "The account service could not confirm this transaction, so it is PENDING. "
                    "Retry with the same request_id to complete it safely (it will never be applied twice).",
                    {"transaction_id": txn.transaction_id, "request_id": txn.request_id, "status": PENDING})


def _lock(session: Session, transaction_id: str) -> Transaction:
    return session.execute(select(Transaction).where(Transaction.transaction_id == transaction_id)
                           .with_for_update().execution_options(populate_existing=True)).scalar_one()


def _entry_dict(e: LedgerEntry) -> dict:
    return {"entry_id": e.entry_id, "transaction_id": e.transaction_id, "type": e.type,
            "amount": fmt_money(e.amount), "balance_after": fmt_money(e.balance_after),
            "counterparty_account": e.counterparty_account, "description": e.description,
            "created_at": iso(e.created_at)}


def _parse_ts(value) -> datetime | None:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
