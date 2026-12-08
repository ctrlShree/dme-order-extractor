from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

OrderStatus = Literal["needs_review", "complete"]


# ---- Auth ----

class UserCreate(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=8, max_length=72)

    @field_validator("password")
    @classmethod
    def password_fits_bcrypt(cls, v: str) -> str:
        # bcrypt rejects inputs over 72 bytes; non-ASCII characters take several bytes each.
        if len(v.encode("utf-8")) > 72:
            raise ValueError("Password must be at most 72 bytes")
        return v


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"


# ---- Orders ----
# Input fields are raw strings: the shared validators parse and check them
# (e.g. DOB as US MM/DD/YYYY), so manual edits and extraction follow the same rules.
# `status` is not accepted from clients; it is always derived from the fields.

class OrderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    patient_first_name: str | None = None
    patient_last_name: str | None = None
    patient_dob: str | None = Field(default=None, description="US format MM/DD/YYYY")
    provider_name: str | None = None
    provider_npi: str | None = None


class OrderUpdate(OrderCreate):
    """PATCH body: only the fields sent are changed."""


class OrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    updated_at: datetime
    patient_first_name: str | None
    patient_last_name: str | None
    patient_dob: date | None
    provider_name: str | None
    provider_credentials: str | None
    provider_npi: str | None
    status: OrderStatus
    extraction: dict | None
    source_filename: str | None
    source_sha256: str | None


class OrderList(BaseModel):
    items: list[OrderOut]
    total: int
    limit: int
    offset: int
