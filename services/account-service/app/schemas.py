"""Request models. Responses are plain dicts built by the models (amounts as 2-decimal strings)."""
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from app.money import MAX_TRANSACTION_AMOUNT, parse_money

ACCOUNT_NUMBER_PATTERN = r"^KB\d{8}$"

SignedAmount = Annotated[Decimal, BeforeValidator(parse_money)]


class OpenAccountRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_type: Literal["SAVINGS", "CURRENT"]


class AccountStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["ACTIVE", "FROZEN", "CLOSED"]
    reason: str | None = Field(default=None, max_length=200)


class PostingEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_number: str = Field(pattern=ACCOUNT_NUMBER_PATTERN)
    amount: SignedAmount

    @model_validator(mode="after")
    def _check_amount(self):
        if self.amount == 0:
            raise ValueError("entry amount must be non-zero")
        if abs(self.amount) > MAX_TRANSACTION_AMOUNT:
            raise ValueError("entry amount exceeds the maximum of 1000000.00")
        return self


class PostingRequest(BaseModel):
    """Balanced set of entries applied atomically. Shape rules per kind:

    DEPOSIT: one credit; WITHDRAWAL: one debit; TRANSFER: one debit + one credit on two different
    accounts summing to zero.
    """

    model_config = ConfigDict(extra="forbid")
    operation_id: str = Field(min_length=8, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$")
    kind: Literal["DEPOSIT", "WITHDRAWAL", "TRANSFER"]
    entries: list[PostingEntry] = Field(min_length=1, max_length=2)

    @model_validator(mode="after")
    def _check_shape(self):
        amounts = [e.amount for e in self.entries]
        if self.kind == "DEPOSIT" and (len(amounts) != 1 or amounts[0] <= 0):
            raise ValueError("DEPOSIT requires exactly one positive entry")
        if self.kind == "WITHDRAWAL" and (len(amounts) != 1 or amounts[0] >= 0):
            raise ValueError("WITHDRAWAL requires exactly one negative entry")
        if self.kind == "TRANSFER":
            if len(amounts) != 2:
                raise ValueError("TRANSFER requires exactly two entries")
            if self.entries[0].account_number == self.entries[1].account_number:
                raise ValueError("TRANSFER entries must reference two different accounts")
            if sum(amounts) != 0:
                raise ValueError("TRANSFER entries must sum to zero")
        return self

    def fingerprint(self) -> dict:
        """Canonical form stored with the posting; a repeat must match it exactly."""
        return {"kind": self.kind,
                "entries": [{"account_number": e.account_number, "amount": f"{e.amount:.2f}"}
                            for e in self.entries]}
