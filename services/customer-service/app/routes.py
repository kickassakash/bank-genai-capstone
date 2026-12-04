"""HTTP routes: /customers (customer + admin) and /internal/customers (service-to-service)."""
from typing import Iterator

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session

from app import service
from app.common.security import CurrentUser, get_current_user, require_admin, require_internal
from app.schemas import (CustomerCreate, CustomerList, CustomerOut, CustomerUpdate, ErrorResponse, KycStatus,
                         KycUpdate)

_ERR = {"model": ErrorResponse}


def get_db(request: Request) -> Iterator[Session]:
    db = request.app.state.session_factory()
    try:
        yield db
    finally:
        db.close()


router = APIRouter(prefix="/customers", tags=["customers"], responses={401: _ERR})
internal_router = APIRouter(prefix="/internal/customers", tags=["internal"],
                            dependencies=[Depends(require_internal)], responses={403: _ERR})


@router.post("", response_model=CustomerOut, status_code=201, summary="Create the caller's customer profile",
             responses={409: _ERR, 422: _ERR})
def create_customer(body: CustomerCreate, user: CurrentUser = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    return service.to_out(service.create_profile(db, user.user_id, body))


@router.get("/me", response_model=CustomerOut, summary="The caller's profile", responses={404: _ERR})
def get_my_profile(user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    return service.to_out(service.require_by_user(db, user.user_id))


@router.patch("/me", response_model=CustomerOut, summary="Update the caller's contact details",
              description="Partial update. Changing full_name or date_of_birth on a VERIFIED profile resets "
                          "kyc_status to PENDING (re-verification required).",
              responses={404: _ERR, 422: _ERR})
def update_my_profile(body: CustomerUpdate, user: CurrentUser = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    return service.to_out(service.update_profile(db, user.user_id, body))


@router.get("", response_model=CustomerList, summary="List all profiles (ADMIN)", responses={403: _ERR})
def list_customers(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                   kyc_status: KycStatus | None = Query(None),
                   _: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)):
    rows, total = service.list_profiles(db, limit, offset, kyc_status)
    return CustomerList(count=len(rows), total=total, limit=limit, offset=offset,
                        items=[service.to_out(c) for c in rows])


@router.put("/{customer_id}/kyc", response_model=CustomerOut, summary="Set a profile's KYC status (ADMIN)",
            responses={403: _ERR, 404: _ERR, 422: _ERR})
def update_kyc(customer_id: str, body: KycUpdate, admin: CurrentUser = Depends(require_admin),
               db: Session = Depends(get_db)):
    return service.to_out(service.set_kyc_status(db, customer_id, body.status, admin.user_id))


@internal_router.get("/by-user/{user_id}", response_model=CustomerOut, summary="Profile for a user id (internal)",
                     responses={404: _ERR})
def get_by_user_internal(user_id: str, db: Session = Depends(get_db)):
    return service.to_out(service.require_by_user(db, user_id))
