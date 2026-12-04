"""Posting engine: applies balanced entries atomically and exactly once per operation_id.

Guarantees
- All entries of an operation are applied in ONE database transaction, or none are.
- Account rows are locked with SELECT ... FOR UPDATE one by one in ascending account-number order, so
  two concurrent transfers A->B and B->A can never deadlock.
- The outcome of an operation_id is final: APPLIED results *and* business rejections (404 / 409 / 422)
  are stored, and every repeat returns the stored outcome with replayed=true without touching balances.
  This makes a caller's retry deterministic (a retried transfer can never succeed after its first
  attempt was reported as failed).
- Two identical operation_ids racing each other: the loser hits the primary-key violation, rolls back
  everything it did and replays the winner's stored outcome.
"""
import logging
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.common.errors import APIError
from app.common.logging import log_fields
from app.models import Account, Posting
from app.money import MAX_BALANCE, fmt_money, iso, utcnow
from app.schemas import PostingRequest

log = logging.getLogger("postings")

APPLIED = "APPLIED"
REJECTED = "REJECTED"


class PostingRejected(Exception):
    """A business rule refused the operation; nothing was applied."""

    def __init__(self, status_code: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}

    def as_stored(self) -> dict:
        return {"error": {"status": self.status_code, "code": self.code, "message": self.message,
                          "details": self.details}}


def execute_posting(factory: sessionmaker, req: PostingRequest) -> dict:
    """Apply (or replay) a posting. Returns the response body; raises APIError on rejection."""
    fingerprint = req.fingerprint()
    session: Session = factory()
    try:
        try:
            with session.begin():
                stored = _find(session, req.operation_id)
                if stored is not None:
                    return _replay(stored, fingerprint)
                accounts = _lock_accounts(session, sorted({e.account_number for e in req.entries}))
                # Re-check after acquiring the locks: a concurrent request with the same operation_id may
                # have committed while we were waiting (READ COMMITTED sees it now).
                stored = _find(session, req.operation_id)
                if stored is not None:
                    return _replay(stored, fingerprint)
                result = _apply(accounts, req)
                session.add(Posting(operation_id=req.operation_id, kind=req.kind, status=APPLIED,
                                    entries=fingerprint["entries"], result=result))
                session.flush()
        except IntegrityError:
            log_fields(log, "posting race detected, replaying stored outcome", operation_id=req.operation_id)
            return _replay_committed(factory, req.operation_id, fingerprint)
        except PostingRejected as rejection:
            replayed = _record_rejection(factory, req, fingerprint, rejection)
            if replayed is not None:
                return replayed
            log_fields(log, "posting rejected", level=logging.WARNING, operation_id=req.operation_id,
                       kind=req.kind, code=rejection.code)
            raise APIError(rejection.status_code, rejection.code, rejection.message,
                           {**rejection.details, "operation_id": req.operation_id, "replayed": False})
    finally:
        session.close()

    log_fields(log, "posting applied", operation_id=req.operation_id, kind=req.kind,
               accounts=[b["account_number"] for b in result["balances"]])
    return {**result, "replayed": False}


# --------------------------------------------------------------------------- internals

def _find(session: Session, operation_id: str) -> Posting | None:
    return session.execute(
        select(Posting).where(Posting.operation_id == operation_id).execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _lock_accounts(session: Session, numbers: list[str]) -> dict[str, Account]:
    """Lock rows in ascending account-number order (deadlock-free); unknown account -> 404 rejection."""
    locked: dict[str, Account] = {}
    for number in numbers:
        account = session.execute(
            select(Account).where(Account.account_number == number)
            .with_for_update().execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if account is None:
            raise PostingRejected(404, "ACCOUNT_NOT_FOUND", f"Account {number} was not found",
                                  {"account_number": number})
        locked[number] = account
    return locked


def _apply(accounts: dict[str, Account], req: PostingRequest) -> dict:
    # 1) every account must be ACTIVE
    for entry in req.entries:
        account = accounts[entry.account_number]
        if account.status != "ACTIVE":
            raise PostingRejected(409, "ACCOUNT_NOT_ACTIVE",
                                  f"Account {account.account_number} is {account.status} and cannot be used",
                                  {"account_number": account.account_number, "status": account.status})
    # 2) compute every resulting balance before mutating anything
    new_balances: dict[str, Decimal] = {}
    for entry in req.entries:
        account = accounts[entry.account_number]
        current = Decimal(account.balance)
        after = current + entry.amount
        if after < 0:
            # Only the debited account's balance is disclosed (the caller owns it).
            raise PostingRejected(
                422, "INSUFFICIENT_FUNDS",
                f"Insufficient funds: debit of {fmt_money(-entry.amount)} exceeds available balance "
                f"of {fmt_money(current)} in account {account.account_number}",
                {"account_number": account.account_number, "available_balance": fmt_money(current),
                 "requested_amount": fmt_money(-entry.amount)})
        if after > MAX_BALANCE:
            raise PostingRejected(422, "BALANCE_LIMIT_EXCEEDED",
                                  f"Credit would exceed the maximum balance of account {account.account_number}",
                                  {"account_number": account.account_number})
        new_balances[entry.account_number] = after
    # 3) apply
    now = utcnow()
    for number, after in new_balances.items():
        accounts[number].balance = after
        accounts[number].updated_at = now
    return {
        "operation_id": req.operation_id,
        "kind": req.kind,
        "balances": [{"account_number": e.account_number, "balance_after": fmt_money(new_balances[e.account_number])}
                     for e in req.entries],
        "posted_at": iso(now),
    }


def _replay(stored: Posting, fingerprint: dict) -> dict:
    if stored.kind != fingerprint["kind"] or stored.entries != fingerprint["entries"]:
        raise APIError(409, "IDEMPOTENCY_CONFLICT",
                       "operation_id was already used for a different posting",
                       {"operation_id": stored.operation_id})
    log_fields(log, "posting replayed", operation_id=stored.operation_id, status=stored.status)
    if stored.status == REJECTED:
        err = stored.result["error"]
        raise APIError(err["status"], err["code"], err["message"],
                       {**(err.get("details") or {}), "operation_id": stored.operation_id, "replayed": True})
    return {**stored.result, "replayed": True}


def _replay_committed(factory: sessionmaker, operation_id: str, fingerprint: dict) -> dict:
    with factory() as session:
        stored = _find(session, operation_id)
        if stored is None:  # should not happen: the unique violation means a row was committed
            raise APIError(409, "POSTING_IN_PROGRESS", "A posting with this operation_id is in progress; retry")
        return _replay(stored, fingerprint)


def _record_rejection(factory: sessionmaker, req: PostingRequest, fingerprint: dict,
                      rejection: PostingRejected) -> dict | None:
    """Persist the rejection so repeats are deterministic. Returns a replay if another request won the race."""
    try:
        with factory() as session, session.begin():
            session.add(Posting(operation_id=req.operation_id, kind=req.kind, status=REJECTED,
                                entries=fingerprint["entries"], result=rejection.as_stored()))
        return None
    except IntegrityError:
        return _replay_committed(factory, req.operation_id, fingerprint)
