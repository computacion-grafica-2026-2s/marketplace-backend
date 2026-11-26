"""Request and response models of the production-structure admin endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.core.decimals import Days

OperationTypeValue = Literal["FABRICATION", "ASSEMBLY", "PACKAGING", "TRANSPORTATION"]
DurationSourceValue = Literal["FIXED", "TRANSPORT_RATE"]

_Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
# Formulas use the restricted language of docs/phase1/02-bom-operations-dag.md (the parser enforces the
# grammar
# and a 1000 character limit; the length is limited here too so that a huge body is refused early).
_Formula = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


# ---------------------------------------------------------------------------- requests
class ComponentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: _Name
    component_product_id: uuid.UUID | None = Field(
        default=None, description="A reusable COMPONENT product, or null for an internal component."
    )
    quantity_formula: _Formula = "1"
    is_active: bool = True


class ComponentUpdate(BaseModel):
    """The referenced product cannot change (delete and recreate the component instead)."""

    model_config = ConfigDict(extra="forbid")

    name: _Name | None = None
    quantity_formula: _Formula | None = None
    is_active: bool | None = None


class OperationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: _Name
    operation_type: OperationTypeValue
    duration_source: DurationSourceValue = "FIXED"
    duration_days: Days | None = Field(default=None, description="Working days. null means unknown.")
    condition_expr: _Formula | None = None
    sequence_hint: Annotated[int, Field(ge=0, le=100000)] = 0
    is_active: bool = True
    product_component_id: uuid.UUID | None = Field(
        default=None, description="Only for an operation of an internal component of this product."
    )


class OperationUpdate(BaseModel):
    """The owning product and component cannot change."""

    model_config = ConfigDict(extra="forbid")

    name: _Name | None = None
    operation_type: OperationTypeValue | None = None
    duration_source: DurationSourceValue | None = None
    duration_days: Days | None = None
    condition_expr: _Formula | None = None
    sequence_hint: Annotated[int, Field(ge=0, le=100000)] | None = None
    is_active: bool | None = None


class DependencyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    predecessor_operation_id: uuid.UUID
    successor_operation_id: uuid.UUID


class ComponentInputCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_component_id: uuid.UUID


class OperationMaterialCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    material_id: uuid.UUID
    quantity_formula: _Formula


class OperationMaterialUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quantity_formula: _Formula


# --------------------------------------------------------------------------- responses
class ComponentResponse(BaseModel):
    id: uuid.UUID
    parent_product_id: uuid.UUID
    component_product_id: uuid.UUID | None
    component_product_code: str | None
    name: str
    quantity_formula: str
    is_active: bool


class OperationMaterialResponse(BaseModel):
    id: uuid.UUID
    operation_id: uuid.UUID
    material_id: uuid.UUID
    material_code: str | None
    quantity_formula: str


class ComponentInputResponse(BaseModel):
    id: uuid.UUID
    operation_id: uuid.UUID
    product_component_id: uuid.UUID


class DependencyResponse(BaseModel):
    id: uuid.UUID
    predecessor_operation_id: uuid.UUID
    successor_operation_id: uuid.UUID


class OperationResponse(BaseModel):
    id: uuid.UUID
    product_id: uuid.UUID
    product_component_id: uuid.UUID | None
    name: str
    operation_type: str
    duration_source: str
    duration_days: str | None
    condition_expr: str | None
    sequence_hint: int
    is_active: bool
    materials: list[OperationMaterialResponse]
    component_inputs: list[ComponentInputResponse]


class ProductionStructure(BaseModel):
    product_id: uuid.UUID
    product_code: str
    product_type: str
    components: list[ComponentResponse]
    operations: list[OperationResponse]
    dependencies: list[DependencyResponse] = Field(
        description="Edges with at least one end among this product's operations."
    )
