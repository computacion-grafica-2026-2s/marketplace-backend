"""Request and response models of the admin endpoints for materials, prices, pricing parameters and
transport rates. Decimal values are strings in responses; requests accept decimal strings or numbers.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from app.core.decimals import Days, Quantity, decimal_text

_Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
_Code = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=50, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$"
    ),
]
_Unit = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)]
_Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]
_Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$", description="ISO 4217 code, upper case")]


# ------------------------------------------------------------------------------------ materials
class MaterialCreate(BaseModel):
    """Stock and price are not part of this body: stock changes through ``PATCH /admin/inventory/{id}``
    and prices through ``POST /admin/prices``."""

    model_config = ConfigDict(extra="forbid")

    code: _Code
    name: _Name
    description: _Description | None = None
    unit: _Unit
    procurement_lead_time_days: Days | None = Field(
        default=None, description="Working days. null means unknown, never zero."
    )
    is_active: bool = True


class MaterialUpdate(BaseModel):
    """Only the fields that are sent change. ``procurement_lead_time_days: null`` sets the lead time to
    unknown. Stock and price fields are rejected (422)."""

    model_config = ConfigDict(extra="forbid")

    name: _Name | None = None
    description: _Description | None = None
    unit: _Unit | None = None
    procurement_lead_time_days: Days | None = None
    is_active: bool | None = None


class CurrentPrice(BaseModel):
    unit_price: str
    currency: str
    effective_from: datetime


class MaterialAdminResponse(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    description: str | None
    unit: str
    on_hand_quantity: str
    reserved_quantity: str
    available_quantity: str
    procurement_lead_time_days: str | None
    is_active: bool
    current_price: CurrentPrice | None
    created_at: datetime
    updated_at: datetime


# -------------------------------------------------------------------------------------- prices
class PriceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    material_id: uuid.UUID
    unit_price: Quantity
    currency: _Currency
    effective_from: AwareDatetime | None = Field(
        default=None, description="Timestamp with time zone. Omitted: now. A future value is allowed."
    )
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None


class PriceResponse(BaseModel):
    id: uuid.UUID
    material_id: uuid.UUID
    unit_price: str
    currency: str
    effective_from: datetime
    created_by: uuid.UUID
    note: str | None
    created_at: datetime


# ------------------------------------------------------------------- pricing parameters
class PricingParameterCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(max_length=100)
    value: Annotated[Decimal, Field(ge=0, allow_inf_nan=False, max_digits=18, decimal_places=6)]
    unit: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30)] | None = None
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None
    effective_from: AwareDatetime | None = None


class PricingParameterResponse(BaseModel):
    id: uuid.UUID
    key: str
    value: str
    unit: str | None
    description: str | None
    effective_from: datetime
    created_by: uuid.UUID
    created_at: datetime


class PricingParameterHistory(BaseModel):
    key: str
    current: PricingParameterResponse | None
    history: list[PricingParameterResponse] = Field(description="Every row of the key, newest first.")


class PricingParameterList(BaseModel):
    items: list[PricingParameterHistory]


# ------------------------------------------------------------------------- transport rates
class TransportRatePut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    country_code: Annotated[str, Field(pattern=r"^[A-Z]{2}$")]
    region_code: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)] | None
    ) = None
    duration_days: Days | None = Field(default=None, description="Working days. null means unknown.")
    price: Annotated[Decimal, Field(ge=0, allow_inf_nan=False, max_digits=18, decimal_places=2)] | None = (
        Field(default=None, description="null means unknown.")
    )
    currency: _Currency
    is_active: bool = True


class TransportRateResponse(BaseModel):
    id: uuid.UUID
    country_code: str
    region_code: str | None
    duration_days: str | None
    price: str | None
    currency: str
    is_active: bool
    updated_at: datetime


def quantity_text(value: Decimal) -> str:
    text = decimal_text(value)
    assert text is not None
    return text


__all__ = ["Quantity"]
