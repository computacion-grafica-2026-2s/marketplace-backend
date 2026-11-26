"""Response models for the products endpoints.

Numeric limits and defaults are decimal strings in canonical form (``"800"``, ``"12.5"``): the
API never emits floats for these values.
"""

import uuid
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.modules.configuration.domain import DATA_INTEGER, DATA_NUMBER, canonical_decimal
from app.modules.products.models import Product, ProductParameter


class ProductResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    description: str | None
    category: str | None
    image_reference: str | None


class EnumOption(BaseModel):
    value: str
    label: str


class ProductParameterResponse(BaseModel):
    name: str
    display_name: str
    data_type: str
    default_value: Any
    min_value: str | None
    max_value: str | None
    step_value: str | None
    unit: str | None
    options: list[EnumOption] | None
    is_required: bool
    display_order: int

    @classmethod
    def from_model(cls, row: ProductParameter) -> "ProductParameterResponse":
        default = row.default_value
        if default is not None and row.data_type in (DATA_NUMBER, DATA_INTEGER):
            default = canonical_decimal(Decimal(str(default)))
        return cls(
            name=row.name,
            display_name=row.display_name,
            data_type=row.data_type,
            default_value=default,
            min_value=_text(row.min_value),
            max_value=_text(row.max_value),
            step_value=_text(row.step_value),
            unit=row.unit,
            options=[EnumOption(value=o["value"], label=o["label"]) for o in row.options]
            if row.options is not None
            else None,
            is_required=row.is_required,
            display_order=row.display_order,
        )


def _text(value: Decimal | None) -> str | None:
    return None if value is None else canonical_decimal(value)


def product_response(product: Product) -> ProductResponse:
    return ProductResponse.model_validate(product)
