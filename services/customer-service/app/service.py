"""Customer profile business logic."""
import logging

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.common.errors import APIError
from app.common.logging import log_fields
from app.models import KYC_PENDING, KYC_VERIFIED, Customer, as_utc
from app.schemas import CustomerCreate, CustomerOut, CustomerUpdate

log = logging.getLogger("customer")

# Changing these after verification invalidates the KYC check.
IDENTITY_FIELDS = ("full_name", "date_of_birth")


def profile_not_found() -> APIError:
    return APIError(404, "PROFILE_NOT_FOUND", "Customer profile not found")


def to_out(customer: Customer) -> CustomerOut:
    out = CustomerOut.model_validate(customer)
    return out.model_copy(update={"created_at": as_utc(customer.created_at),
                                  "updated_at": as_utc(customer.updated_at)})


def get_by_user(db: Session, user_id: str) -> Customer | None:
    return db.scalar(select(Customer).where(Customer.user_id == user_id))


def require_by_user(db: Session, user_id: str) -> Customer:
    customer = get_by_user(db, user_id)
    if customer is None:
        raise profile_not_found()
    return customer


def create_profile(db: Session, user_id: str, data: CustomerCreate) -> Customer:
    if get_by_user(db, user_id) is not None:
        raise APIError(409, "PROFILE_EXISTS", "A customer profile already exists for this user")
    customer = Customer(user_id=user_id, kyc_status=KYC_PENDING, **data.model_dump())
    db.add(customer)
    try:
        db.commit()
    except IntegrityError:  # concurrent create for the same user
        db.rollback()
        raise APIError(409, "PROFILE_EXISTS", "A customer profile already exists for this user")
    db.refresh(customer)
    # Never log email/phone/name values: identifiers only.
    log_fields(log, "customer profile created", customer_id=customer.customer_id, user_id=user_id)
    return customer


def update_profile(db: Session, user_id: str, patch: CustomerUpdate) -> Customer:
    customer = db.scalar(select(Customer).where(Customer.user_id == user_id).with_for_update())
    if customer is None:
        raise profile_not_found()
    changed = [name for name, value in patch.changes().items() if getattr(customer, name) != value]
    for name in changed:
        setattr(customer, name, getattr(patch, name))
    kyc_reset = customer.kyc_status == KYC_VERIFIED and any(f in changed for f in IDENTITY_FIELDS)
    if kyc_reset:
        customer.kyc_status = KYC_PENDING
    db.commit()
    db.refresh(customer)
    log_fields(log, "customer profile updated", customer_id=customer.customer_id, user_id=user_id,
               changed_fields=changed, kyc_reset=kyc_reset)
    return customer


def list_profiles(db: Session, limit: int, offset: int, kyc_status: str | None) -> tuple[list[Customer], int]:
    query = select(Customer)
    count_query = select(func.count()).select_from(Customer)
    if kyc_status:
        query = query.where(Customer.kyc_status == kyc_status)
        count_query = count_query.where(Customer.kyc_status == kyc_status)
    total = db.scalar(count_query) or 0
    rows = db.scalars(query.order_by(Customer.created_at.desc(), Customer.customer_id)
                      .limit(limit).offset(offset)).all()
    return list(rows), total


def set_kyc_status(db: Session, customer_id: str, status: str, admin_user_id: str) -> Customer:
    customer = db.scalar(select(Customer).where(Customer.customer_id == customer_id).with_for_update())
    if customer is None:
        raise profile_not_found()
    previous = customer.kyc_status
    customer.kyc_status = status
    db.commit()
    db.refresh(customer)
    # Audit trail for an admin decision.
    log_fields(log, "kyc status changed", customer_id=customer_id, user_id=customer.user_id,
               previous_status=previous, new_status=status, changed_by=admin_user_id)
    return customer
