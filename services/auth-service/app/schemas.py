"""Request/response models for the auth API (see docs/00-contracts.md §5)."""
import datetime
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.passwords import BCRYPT_MAX_BYTES

USERNAME_RE = re.compile(r"^[a-z0-9_.]{3,32}$")
Role = Literal["CUSTOMER", "ADMIN"]


def normalize_username(value: str) -> str:
    return value.strip().lower()


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(..., description="3-32 chars: a-z, 0-9, '_' or '.' (stored lowercase)",
                          examples=["asha.k"])
    password: str = Field(..., min_length=8, description="At least 8 characters (max 72 bytes)")
    email: EmailStr | None = None

    @field_validator("username")
    @classmethod
    def _username(cls, v: str) -> str:
        v = normalize_username(v)
        if not USERNAME_RE.fullmatch(v):
            raise ValueError("username must be 3-32 characters of a-z, 0-9, '_' or '.'")
        return v

    @field_validator("password")
    @classmethod
    def _password(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("password must not be blank")
        if len(v.encode("utf-8")) > BCRYPT_MAX_BYTES:
            raise ValueError(f"password must be at most {BCRYPT_MAX_BYTES} bytes")
        return v

    @field_validator("email")
    @classmethod
    def _email(cls, v: str | None) -> str | None:
        return v.lower() if v else None


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)

    @field_validator("username")
    @classmethod
    def _username(cls, v: str) -> str:
        return normalize_username(v)


class RegisterResponse(BaseModel):
    user_id: str
    username: str
    role: Role
    created_at: datetime.datetime


class LoginResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int = Field(..., description="Token lifetime in seconds")
    user_id: str
    username: str
    role: Role


class ValidateResponse(BaseModel):
    valid: bool = True
    user_id: str
    username: str
    role: Role


class UserResponse(BaseModel):
    user_id: str
    username: str
    email: str | None
    role: Role
    is_active: bool
    created_at: datetime.datetime
    last_login_at: datetime.datetime | None


class ErrorDetail(BaseModel):
    code: str
    message: str
    correlation_id: str
    details: dict = {}


class ErrorResponse(BaseModel):
    """Standard error envelope returned for every non-2xx response."""
    error: ErrorDetail
