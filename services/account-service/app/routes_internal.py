"""Internal service-to-service endpoints (X-Internal-Token). Never exposed by the gateway."""
from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.common.security import require_internal
from app.deps import get_db, get_session_factory
from app.models import Account
from app.postings import execute_posting
from app.routes_public import load_account
from app.schemas import PostingRequest

router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[Depends(require_internal)])


@router.get("/accounts/{account_number}", summary="Account by number (internal)")
def internal_get_account(account_number: str = Path(max_length=20), db: Session = Depends(get_db)) -> dict:
    return load_account(db, account_number).to_dict()


@router.get("/accounts", summary="Accounts of one user (internal)")
def internal_list_accounts(owner_user_id: str = Query(min_length=1, max_length=64),
                           db: Session = Depends(get_db)) -> list[dict]:
    stmt = select(Account).where(Account.owner_user_id == owner_user_id).order_by(Account.account_number)
    return [a.to_dict() for a in db.execute(stmt).scalars()]


@router.post("/postings", summary="Apply balanced entries atomically and idempotently (internal)")
def post_entries(body: PostingRequest, factory: sessionmaker = Depends(get_session_factory)) -> dict:
    return execute_posting(factory, body)
