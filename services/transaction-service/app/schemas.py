"""Request models with the contract's validation rules (violations -> 422 VALIDATION_ERROR)."""
from decimal import Decimal
from typing import Annotated

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field

from app.money import MAX_TRANSACTION_AMOUNT, parse_money

ACCOUNT_NUMBER = Annotated[str, Field(pattern=r"^KB\d{8}$", description="KB + 8 digits")]
REQUEST_ID = Annotated[str, Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$",
                                  description="Client idempotency key, 8-64 chars [A-Za-z0-9-_]")]


def _positive_capped(amount: Decimal) -> Decimal:
    if amount <= 0:
        raise ValueError("amount must be greater than 0")
    if amount > MAX_TRANSACTION_AMOUNT:
        raise ValueError("amount must not exceed 1000000.00")
    return amount


def _clean_description(value: str | None) -> str | None:
    if value is None:
        return None
    value = " ".join(value.split())  # collapse whitespace / strip control line breaks
    return value or None


Amount = Annotated[Decimal, BeforeValidator(parse_money), AfterValidator(_positive_capped),
                   Field(description="> 0, <= 1000000.00, max 2 decimals; number or string")]
Description = Annotated[str | None, Field(default=None, max_length=140), AfterValidator(_clean_description)]


class CashRequest(BaseModel):
    """Deposit or withdrawal on one of the caller's accounts."""

    model_config = ConfigDict(extra="forbid")
    account_number: ACCOUNT_NUMBER
    amount: Amount
    description: Description = None
    request_id: REQUEST_ID | None = None


class TransferRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: REQUEST_ID
    from_account: ACCOUNT_NUMBER
    to_account: ACCOUNT_NUMBER
    amount: Amount
    description: Description = None
