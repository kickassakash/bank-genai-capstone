"""Public (JWT) endpoints of transaction-service."""
import uuid
from datetime import date

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse

from app.common.security import CurrentUser, get_current_user
from app.models import DEPOSIT, TRANSFER, WITHDRAWAL
from app.schemas import CashRequest, TransferRequest
from app.service import REPLAY_HEADERS, Intent, Outcome, TransactionService

router = APIRouter(tags=["transactions"])

_IDEMPOTENCY_DOC = ("201 when executed now; 200 with `idempotent_replay: true` and header "
                    "`Idempotent-Replayed: true` when the same request_id + payload was already processed.")


def get_service(request: Request) -> TransactionService:
    return request.app.state.transaction_service


def _respond(outcome: Outcome) -> JSONResponse:
    if outcome.replay:
        return JSONResponse(status_code=200, content=outcome.body, headers=REPLAY_HEADERS)
    return JSONResponse(status_code=201, content=outcome.body)


@router.post("/transactions/deposit", status_code=201, summary="Deposit into one of your accounts",
             description=_IDEMPOTENCY_DOC)
def deposit(body: CashRequest, user: CurrentUser = Depends(get_current_user),
            service: TransactionService = Depends(get_service)):
    intent = Intent(type=DEPOSIT, request_id=body.request_id or str(uuid.uuid4()), amount=body.amount,
                    description=body.description, account_number=body.account_number)
    return _respond(service.execute(user, intent))


@router.post("/transactions/withdraw", status_code=201, summary="Withdraw from one of your accounts",
             description=_IDEMPOTENCY_DOC)
def withdraw(body: CashRequest, user: CurrentUser = Depends(get_current_user),
             service: TransactionService = Depends(get_service)):
    intent = Intent(type=WITHDRAWAL, request_id=body.request_id or str(uuid.uuid4()), amount=body.amount,
                    description=body.description, account_number=body.account_number)
    return _respond(service.execute(user, intent))


@router.post("/transactions/transfer", status_code=201, summary="Transfer from your account to any account",
             description=_IDEMPOTENCY_DOC)
def transfer(body: TransferRequest, user: CurrentUser = Depends(get_current_user),
             service: TransactionService = Depends(get_service)):
    intent = Intent(type=TRANSFER, request_id=body.request_id, amount=body.amount, description=body.description,
                    from_account=body.from_account, to_account=body.to_account)
    return _respond(service.execute(user, intent))


@router.get("/transactions/{transaction_id}", summary="One transaction (participant or admin)")
def get_transaction(transaction_id: str = Path(max_length=64), user: CurrentUser = Depends(get_current_user),
                    service: TransactionService = Depends(get_service)) -> dict:
    return service.get_transaction(user, transaction_id)


@router.get("/accounts/{account_number}/statement", summary="Account statement, newest first (owner or admin)")
def statement(account_number: str = Path(max_length=20),
              date_from: date | None = Query(default=None, alias="from", description="YYYY-MM-DD (UTC, inclusive)"),
              date_to: date | None = Query(default=None, alias="to", description="YYYY-MM-DD (UTC, inclusive)"),
              limit: int = Query(default=100, ge=1, le=500),
              user: CurrentUser = Depends(get_current_user),
              service: TransactionService = Depends(get_service)) -> dict:
    return service.statement(user, account_number, date_from, date_to, limit)
