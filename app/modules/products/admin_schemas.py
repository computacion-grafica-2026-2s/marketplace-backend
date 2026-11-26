"""Request and response models of the admin product endpoints. Decimal values are strings in responses."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.core.decimals import decimal_text
from app.modules.products.models import Product, ProductParameter

ProductType = Literal["SELLABLE", "COMPONENT"]
DataType = Literal["NUMBER", "INTEGER", "ENUM", "BOOLEAN"]

# The patterns of the cad-job contract (cad-job.schema.json): the template id is a logical id, never a path.
TEMPLATE_ID_PATTERN = r"^[a-z0-9][a-z0-9._-]*$"
PRODUCT_CODE_PATTERN = r"^[A-Z0-9_]+$"
PARAMETER_NAME_PATTERN = r"^[a-z][a-z0-9_]*$"

_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_Limit = Annotated[Decimal, Field(allow_inf_nan=False, max_digits=18, decimal_places=4)]


class ProductCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: Annotated[str, Field(pattern=PRODUCT_CODE_PATTERN, max_length=50)]
    name: Annotated[_Text, Field(max_length=200)]
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)] | None = None
    category: Annotated[_Text, Field(max_length=100)] | None = None
    product_type: ProductType = "SELLABLE"
    image_reference: Annotated[_Text, Field(max_length=500)] | None = None
    inventor_template_id: Annotated[str, Field(pattern=TEMPLATE_ID_PATTERN, max_length=100)] | None = Field(
        default=None, description="Logical template id (never a path). Required for SELLABLE products."
    )
    inventor_template_version: Annotated[_Text, Field(max_length=50)] | None = None
    is_active: bool = Field(
        default=False,
        description=(
            "Created inactive by default. A SELLABLE product needs its production structure (operations with "
            "exactly one TRANSPORTATION terminal after PACKAGING) before it can be active: build it while "
            "inactive, then PATCH is_active to true, which validates the whole structure."
        ),
    )


class ProductUpdate(BaseModel):
    """The code and the product type cannot change. Only the fields that are sent change."""

    model_config = ConfigDict(extra="forbid")

    name: Annotated[_Text, Field(max_length=200)] | None = None
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)] | None = None
    category: Annotated[_Text, Field(max_length=100)] | None = None
    image_reference: Annotated[_Text, Field(max_length=500)] | None = None
    inventor_template_id: Annotated[str, Field(pattern=TEMPLATE_ID_PATTERN, max_length=100)] | None = None
    inventor_template_version: Annotated[_Text, Field(max_length=50)] | None = None
    is_active: bool | None = None


class EnumOptionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: Annotated[_Text, Field(max_length=100)]
    label: Annotated[_Text, Field(max_length=200)]


class ParameterCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(pattern=PARAMETER_NAME_PATTERN, max_length=60)]
    display_name: Annotated[_Text, Field(max_length=200)]
    inventor_parameter_name: Annotated[_Text, Field(max_length=100)] | None = None
    data_type: DataType
    default_value: Any = Field(
        default=None, description="A number (or decimal string), text or boolean, per data_type."
    )
    min_value: _Limit | None = None
    max_value: _Limit | None = None
    step_value: _Limit | None = None
    unit: Annotated[_Text, Field(max_length=20)] | None = None
    options: list[EnumOptionInput] | None = None
    is_required: bool = True
    display_order: Annotated[int, Field(ge=0, le=10000)] = 0


class ParameterUpdate(BaseModel):
    """The name cannot change. Only the fields that are sent change; the result is validated as a whole."""

    model_config = ConfigDict(extra="forbid")

    display_name: Annotated[_Text, Field(max_length=200)] | None = None
    inventor_parameter_name: Annotated[_Text, Field(max_length=100)] | None = None
    data_type: DataType | None = None
    default_value: Any = None
    min_value: _Limit | None = None
    max_value: _Limit | None = None
    step_value: _Limit | None = None
    unit: Annotated[_Text, Field(max_length=20)] | None = None
    options: list[EnumOptionInput] | None = None
    is_required: bool | None = None
    display_order: Annotated[int, Field(ge=0, le=10000)] | None = None


class AdminOption(BaseModel):
    value: str
    label: str


class AdminParameterResponse(BaseModel):
    id: uuid.UUID
    product_id: uuid.UUID
    name: str
    display_name: str
    inventor_parameter_name: str | None
    data_type: str
    default_value: Any
    min_value: str | None
    max_value: str | None
    step_value: str | None
    unit: str | None
    options: list[AdminOption] | None
    is_required: bool
    display_order: int

    @classmethod
    def from_model(cls, row: ProductParameter) -> AdminParameterResponse:
        default = row.default_value
        if default is not None and row.data_type in ("NUMBER", "INTEGER"):
            default = decimal_text(Decimal(str(default)))
        return cls(
            id=row.id,
            product_id=row.product_id,
            name=row.name,
            display_name=row.display_name,
            inventor_parameter_name=row.inventor_parameter_name,
            data_type=row.data_type,
            default_value=default,
            min_value=decimal_text(row.min_value),
            max_value=decimal_text(row.max_value),
            step_value=decimal_text(row.step_value),
            unit=row.unit,
            options=None if row.options is None else [AdminOption(**o) for o in row.options],
            is_required=row.is_required,
            display_order=row.display_order,
        )


class AdminProductResponse(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    description: str | None
    category: str | None
    product_type: str
    image_reference: str | None
    inventor_template_id: str | None
    inventor_template_version: str | None
    is_active: bool
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(cls, row: Product) -> AdminProductResponse:
        return cls.model_validate(row, from_attributes=True)


class AdminProductDetail(AdminProductResponse):
    parameters: list[AdminParameterResponse]
