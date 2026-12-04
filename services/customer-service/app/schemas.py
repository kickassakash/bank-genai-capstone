"""Request/response models and input normalisation for customer profiles (docs/00-contracts.md §5)."""
import datetime
import re
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, EmailStr, Field, model_validator

KycStatus = Literal["PENDING", "VERIFIED", "REJECTED"]

MIN_AGE_YEARS = 18
NAME_MIN, NAME_MAX = 2, 100
ADDRESS_MIN, ADDRESS_MAX = 5, 300
_NAME_PUNCTUATION = set(" .'-")
_E164 = re.compile(r"^\+[1-9]\d{7,14}$")
_INDIA_MOBILE = re.compile(r"^[6-9]\d{9}$")
_PHONE_SEPARATORS = re.compile(r"[\s\-().]")


def _strip(value):
    return value.strip() if isinstance(value, str) else value


def normalize_full_name(value: str) -> str:
    name = " ".join(value.split())
    if not NAME_MIN <= len(name) <= NAME_MAX:
        raise ValueError(f"full_name must be {NAME_MIN}-{NAME_MAX} characters")
    if not any(ch.isalpha() for ch in name) or not all(ch.isalpha() or ch in _NAME_PUNCTUATION for ch in name):
        raise ValueError("full_name may only contain letters, spaces, apostrophes, hyphens and dots")
    return name


def normalize_phone(value: str) -> str:
    """Accept E.164 (+919876543210) or a 10-digit Indian mobile (9876543210); store E.164."""
    compact = _PHONE_SEPARATORS.sub("", value)
    if _E164.fullmatch(compact):
        return compact
    if _INDIA_MOBILE.fullmatch(compact):
        return "+91" + compact
    raise ValueError("phone must be in E.164 format (e.g. +919876543210) or a 10-digit Indian mobile number")


def validate_date_of_birth(value: datetime.date) -> datetime.date:
    today = datetime.date.today()
    if value > today:
        raise ValueError("date_of_birth cannot be in the future")
    if value.year < 1900:
        raise ValueError("date_of_birth is not plausible")
    age = today.year - value.year - ((today.month, today.day) < (value.month, value.day))
    if age < MIN_AGE_YEARS:
        raise ValueError(f"customer must be at least {MIN_AGE_YEARS} years old")
    return value


def normalize_address(value: str) -> str | None:
    lines = [" ".join(line.split()) for line in value.splitlines()]
    address = "\n".join(line for line in lines if line)
    if not address:
        return None
    if not ADDRESS_MIN <= len(address) <= ADDRESS_MAX:
        raise ValueError(f"address must be {ADDRESS_MIN}-{ADDRESS_MAX} characters")
    if any(ord(ch) < 32 and ch != "\n" for ch in address):
        raise ValueError("address contains control characters")
    return address


FullName = Annotated[str, BeforeValidator(_strip), Field(max_length=200), AfterValidator(normalize_full_name)]
Phone = Annotated[str, Field(max_length=32), AfterValidator(normalize_phone)]
Email = Annotated[EmailStr, Field(max_length=254), AfterValidator(lambda v: v.lower())]
DateOfBirth = Annotated[datetime.date, AfterValidator(validate_date_of_birth)]
Address = Annotated[str, Field(max_length=600), AfterValidator(normalize_address)]


class CustomerCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    full_name: FullName = Field(examples=["Asha Kumar"])
    email: Email = Field(examples=["asha.kumar@example.com"])
    phone: Phone = Field(examples=["+919876543210"])
    date_of_birth: DateOfBirth | None = Field(default=None, examples=["1990-05-17"])
    address: Address | None = Field(default=None, examples=["12 MG Road, Bengaluru 560001"])


class CustomerUpdate(BaseModel):
    """Partial update. kyc_status and identifiers cannot be changed here."""
    model_config = ConfigDict(extra="forbid")

    full_name: FullName | None = None
    email: Email | None = None
    phone: Phone | None = None
    date_of_birth: DateOfBirth | None = None
    address: Address | None = None

    @model_validator(mode="after")
    def _check(self):
        if not self.model_fields_set:
            raise ValueError("at least one field must be provided")
        for required in ("full_name", "email", "phone"):
            if required in self.model_fields_set and getattr(self, required) is None:
                raise ValueError(f"{required} cannot be null")
        return self

    def changes(self) -> dict:
        return {name: getattr(self, name) for name in self.model_fields_set}


class KycUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: KycStatus


class CustomerOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    customer_id: str
    user_id: str
    full_name: str
    email: str
    phone: str
    date_of_birth: datetime.date | None
    address: str | None
    kyc_status: KycStatus
    created_at: datetime.datetime
    updated_at: datetime.datetime


class CustomerList(BaseModel):
    count: int = Field(description="Number of items in this page")
    total: int = Field(description="Total matching profiles")
    limit: int
    offset: int
    items: list[CustomerOut]


class ErrorDetail(BaseModel):
    code: str
    message: str
    correlation_id: str
    details: dict = {}


class ErrorResponse(BaseModel):
    """Standard error envelope returned for every non-2xx response."""
    error: ErrorDetail
