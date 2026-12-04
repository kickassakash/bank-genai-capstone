"""Public (JWT) endpoints: open and view accounts."""
import logging
from decimal import Decimal

from fastapi import APIRouter, Depends, Path
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.clients import CustomerClient
from app.common.errors import APIError
from app.common.logging import log_fields
from app.common.security import CurrentUser, get_current_user, require_admin
from app.deps import get_customer_client, get_db, get_session_factory
from app.models import Account, next_account_number
from app.money import utcnow
from app.schemas import AccountStatusUpdate, OpenAccountRequest

log = logging.getLogger("accounts")
router = APIRouter(tags=["accounts"])

_NUMBER_ATTEMPTS = 3


def load_account(db: Session, account_number: str, *, for_update: bool = False) -> Account:
    stmt = select(Account).where(Account.account_number == account_number)
    if for_update:
        stmt = stmt.with_for_update()
    account = db.execute(stmt).scalar_one_or_none()
    if account is None:
        raise APIError(404, "ACCOUNT_NOT_FOUND", f"Account {account_number} was not found")
    return account


def _authorize_view(user: CurrentUser, account: Account) -> None:
    if not user.is_admin and account.owner_user_id != user.user_id:
        raise APIError(403, "FORBIDDEN", "You do not have access to this account")


@router.post("/accounts", status_code=201, summary="Open a new account for the caller")
def open_account(body: OpenAccountRequest,
                 user: CurrentUser = Depends(get_current_user),
                 factory: sessionmaker = Depends(get_session_factory),
                 customers: CustomerClient = Depends(get_customer_client)) -> dict:
    profile = customers.get_profile_by_user(user.user_id)
    if profile is None:
        raise APIError(400, "PROFILE_REQUIRED",
                       "A customer profile is required before opening an account (POST /customers)")
    customer_id = str(profile["customer_id"])

    for attempt in range(1, _NUMBER_ATTEMPTS + 1):
        try:
            with factory() as db, db.begin():
                account = Account(account_number=next_account_number(db), account_type=body.account_type,
                                  currency="INR", balance=Decimal("0.00"), status="ACTIVE",
                                  customer_id=customer_id, owner_user_id=user.user_id)
                db.add(account)
            break
        except IntegrityError:
            # Only reachable with the max+1 fallback (no sequence) under concurrency.
            if attempt == _NUMBER_ATTEMPTS:
                raise APIError(409, "ACCOUNT_NUMBER_CONFLICT", "Could not allocate an account number; retry")
    log_fields(log, "account opened", account_number=account.account_number,
               account_type=account.account_type, user_id=user.user_id)
    return account.to_dict()


@router.get("/accounts", summary="List the caller's accounts (admin: all accounts)")
def list_accounts(user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> list[dict]:
    stmt = select(Account).order_by(Account.account_number)
    if not user.is_admin:
        stmt = stmt.where(Account.owner_user_id == user.user_id)
    return [a.to_dict() for a in db.execute(stmt).scalars()]


@router.get("/accounts/{account_number}", summary="Get one account (owner or admin)")
def get_account(account_number: str = Path(max_length=20),
                user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    account = load_account(db, account_number)
    _authorize_view(user, account)
    return account.to_dict()


@router.put("/accounts/{account_number}/status", summary="Freeze, unfreeze or close an account (admin)")
def update_status(body: AccountStatusUpdate, account_number: str = Path(max_length=20),
                  admin: CurrentUser = Depends(require_admin),
                  factory: sessionmaker = Depends(get_session_factory)) -> dict:
    with factory() as db, db.begin():
        account = load_account(db, account_number, for_update=True)
        previous = account.status
        if previous == "CLOSED" and body.status != "CLOSED":
            raise APIError(409, "ACCOUNT_CLOSED", "A closed account cannot be reopened")
        if body.status == "CLOSED" and account.balance != 0:
            raise APIError(409, "ACCOUNT_BALANCE_NOT_ZERO", "Only an account with a zero balance can be closed")
        account.status = body.status
        account.updated_at = utcnow()
    log_fields(log, "account status changed", account_number=account_number, previous=previous,
               status=body.status, admin_user_id=admin.user_id)
    return account.to_dict()
