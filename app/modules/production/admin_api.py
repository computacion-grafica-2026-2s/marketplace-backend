"""Admin routes for the production structure (role ADMIN only).

Reading, and one resource endpoint set per entity: components, operations, dependencies, component inputs and
operation materials. Every write is validated by the production validators in the same transaction and refused
with 422 ``INVALID_PRODUCT_STRUCTURE`` when the product's structure would become invalid.
Routers hold no logic.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session

from app.core.clock import Clock, get_clock
from app.core.database import get_session
from app.modules.authentication.dependencies import require_admin
from app.modules.production import admin_service as service
from app.modules.production.admin_schemas import (
    ComponentCreate,
    ComponentInputCreate,
    ComponentInputResponse,
    ComponentResponse,
    ComponentUpdate,
    DependencyCreate,
    DependencyResponse,
    OperationCreate,
    OperationMaterialCreate,
    OperationMaterialResponse,
    OperationMaterialUpdate,
    OperationResponse,
    OperationUpdate,
    ProductionStructure,
)
from app.modules.users.models import User

router = APIRouter(prefix="/admin", tags=["admin"])

SessionDep = Annotated[Session, Depends(get_session)]
ClockDep = Annotated[Clock, Depends(get_clock)]
AdminDep = Annotated[User, Depends(require_admin)]

_STRUCTURE_ERRORS: dict[int | str, dict[str, str]] = {
    422: {"description": "Validation failed, or the change would make the production structure invalid"}
}


@router.get(
    "/products/{product_id}/production",
    response_model=ProductionStructure,
    summary="Production structure of a product: components, operations, dependencies, inputs, materials",
)
def get_production(product_id: uuid.UUID, _admin: AdminDep, session: SessionDep) -> ProductionStructure:
    return service.get_structure(session, product_id)


# ------------------------------------------------------------------------------ components
@router.post(
    "/products/{product_id}/components",
    status_code=201,
    response_model=ComponentResponse,
    responses=_STRUCTURE_ERRORS,
    summary="Add a component (reusable COMPONENT product or internal) to a product",
)
def create_component(
    product_id: uuid.UUID, body: ComponentCreate, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> ComponentResponse:
    return service.create_component(session, admin, product_id, body, clock())


@router.patch(
    "/product-components/{component_id}",
    response_model=ComponentResponse,
    responses=_STRUCTURE_ERRORS,
    summary="Update a component (name, quantity formula, active flag)",
)
def update_component(
    component_id: uuid.UUID, body: ComponentUpdate, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> ComponentResponse:
    return service.update_component(session, admin, component_id, body, clock())


@router.delete(
    "/product-components/{component_id}",
    status_code=204,
    responses=_STRUCTURE_ERRORS,
    summary="Delete a component and the operations of an internal component",
)
def delete_component(
    component_id: uuid.UUID, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> Response:
    service.delete_component(session, admin, component_id, clock())
    return Response(status_code=204)


# ------------------------------------------------------------------------------ operations
@router.post(
    "/products/{product_id}/operations",
    status_code=201,
    response_model=OperationResponse,
    responses=_STRUCTURE_ERRORS,
    summary="Add a production operation to a product",
)
def create_operation(
    product_id: uuid.UUID, body: OperationCreate, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> OperationResponse:
    return service.create_operation(session, admin, product_id, body, clock())


@router.patch(
    "/operations/{operation_id}",
    response_model=OperationResponse,
    responses=_STRUCTURE_ERRORS,
    summary="Update an operation (name, type, duration, condition, hint, active flag)",
)
def update_operation(
    operation_id: uuid.UUID, body: OperationUpdate, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> OperationResponse:
    return service.update_operation(session, admin, operation_id, body, clock())


@router.delete(
    "/operations/{operation_id}",
    status_code=204,
    responses=_STRUCTURE_ERRORS,
    summary="Delete an operation with its dependencies, component inputs and materials",
)
def delete_operation(
    operation_id: uuid.UUID, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> Response:
    service.delete_operation(session, admin, operation_id, clock())
    return Response(status_code=204)


# ---------------------------------------------------------------------------- dependencies
@router.post(
    "/operation-dependencies",
    status_code=201,
    response_model=DependencyResponse,
    responses=_STRUCTURE_ERRORS,
    summary="Add a dependency edge between two operations of the same product",
)
def create_dependency(
    body: DependencyCreate, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> DependencyResponse:
    return service.create_dependency(session, admin, body, clock())


@router.delete(
    "/operation-dependencies/{dependency_id}",
    status_code=204,
    responses=_STRUCTURE_ERRORS,
    summary="Delete a dependency edge",
)
def delete_dependency(
    dependency_id: uuid.UUID, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> Response:
    service.delete_dependency(session, admin, dependency_id, clock())
    return Response(status_code=204)


# ------------------------------------------------------------------------ component inputs
@router.post(
    "/operations/{operation_id}/component-inputs",
    status_code=201,
    response_model=ComponentInputResponse,
    responses=_STRUCTURE_ERRORS,
    summary="Make an operation wait for a whole component",
)
def create_component_input(
    operation_id: uuid.UUID, body: ComponentInputCreate, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> ComponentInputResponse:
    return service.create_component_input(session, admin, operation_id, body, clock())


@router.delete(
    "/operation-component-inputs/{input_id}",
    status_code=204,
    responses=_STRUCTURE_ERRORS,
    summary="Remove a component input of an operation",
)
def delete_component_input(
    input_id: uuid.UUID, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> Response:
    service.delete_component_input(session, admin, input_id, clock())
    return Response(status_code=204)


# ------------------------------------------------------------------------ operation materials
@router.post(
    "/operations/{operation_id}/materials",
    status_code=201,
    response_model=OperationMaterialResponse,
    responses=_STRUCTURE_ERRORS,
    summary="Add a material with a quantity formula to an operation",
)
def create_operation_material(
    operation_id: uuid.UUID,
    body: OperationMaterialCreate,
    admin: AdminDep,
    session: SessionDep,
    clock: ClockDep,
) -> OperationMaterialResponse:
    return service.create_operation_material(session, admin, operation_id, body, clock())


@router.patch(
    "/operation-materials/{item_id}",
    response_model=OperationMaterialResponse,
    responses=_STRUCTURE_ERRORS,
    summary="Change the quantity formula of an operation material",
)
def update_operation_material(
    item_id: uuid.UUID, body: OperationMaterialUpdate, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> OperationMaterialResponse:
    return service.update_operation_material(session, admin, item_id, body, clock())


@router.delete(
    "/operation-materials/{item_id}",
    status_code=204,
    responses=_STRUCTURE_ERRORS,
    summary="Remove a material from an operation",
)
def delete_operation_material(
    item_id: uuid.UUID, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> Response:
    service.delete_operation_material(session, admin, item_id, clock())
    return Response(status_code=204)
