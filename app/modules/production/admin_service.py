"""Admin maintenance of the production structure: components, operations, dependencies, component inputs and
operation materials.

Every write runs in ONE transaction: take the structure lock, change the rows, flush, run the production
validators on the resulting structure (``structure_check.validate_products``), write the audit row, commit.
A validator failure (422 ``INVALID_PRODUCT_STRUCTURE``, one detail per finding with the validator code in
``field``) rolls everything back, so nothing is persisted.

All structure writes are serialized with one transaction-level advisory lock (they are rare admin actions), so
two concurrent edits cannot each validate against a snapshot that lacks the other.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.decimals import decimal_text
from app.core.exceptions import ConflictError, ErrorDetail, NotFoundError, UnprocessableError
from app.modules.materials import audit
from app.modules.materials.models import Material
from app.modules.production import structure_check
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
from app.modules.production.models import (
    OperationComponentInput,
    OperationDependency,
    OperationMaterial,
    ProductComponent,
    ProductionOperation,
)
from app.modules.production.structure_check import InvalidProductStructureError
from app.modules.products import service as products_service
from app.modules.products.models import Product
from app.modules.users.models import User

ENTITY_COMPONENT = "PRODUCT_COMPONENT"
ENTITY_OPERATION = "PRODUCTION_OPERATION"
ENTITY_DEPENDENCY = "OPERATION_DEPENDENCY"
ENTITY_INPUT = "OPERATION_COMPONENT_INPUT"
ENTITY_OPERATION_MATERIAL = "OPERATION_MATERIAL"

STRUCTURE_LOCK = "production-structure"


class _NotFound(NotFoundError):
    def __init__(self, what: str) -> None:
        super().__init__(f"{what} not found.")


def _run[T](session: Session, work: Callable[[], T]) -> T:
    try:
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:name, 0))"), {"name": STRUCTURE_LOCK}
        )
        result = work()
        session.commit()
        return result
    except IntegrityError:
        session.rollback()
        raise ConflictError("The change conflicts with existing data.") from None
    except BaseException:
        session.rollback()
        raise


def _invalid(field: str, issue: str, code: str = "VALIDATION_FAILED") -> UnprocessableError:
    return UnprocessableError("The request is not valid.", code=code, details=[ErrorDetail(field, issue)])


def _product(session: Session, product_id: uuid.UUID) -> Product:
    row = products_service.get_product_any(session, product_id)
    if row is None:
        raise _NotFound("Product")
    return row


def _operation(session: Session, operation_id: uuid.UUID) -> ProductionOperation:
    row = session.get(ProductionOperation, operation_id, populate_existing=True)
    if row is None:
        raise _NotFound("Operation")
    return row


def _component(session: Session, component_id: uuid.UUID) -> ProductComponent:
    row = session.get(ProductComponent, component_id, populate_existing=True)
    if row is None:
        raise _NotFound("Component")
    return row


# ------------------------------------------------------------------------------ read model
def _component_response(row: ProductComponent, codes: dict[uuid.UUID, str]) -> ComponentResponse:
    return ComponentResponse(
        id=row.id,
        parent_product_id=row.parent_product_id,
        component_product_id=row.component_product_id,
        component_product_code=None
        if row.component_product_id is None
        else codes.get(row.component_product_id),
        name=row.name,
        quantity_formula=row.quantity_formula,
        is_active=row.is_active,
    )


def _operation_response(
    row: ProductionOperation,
    materials: list[OperationMaterialResponse],
    inputs: list[ComponentInputResponse],
) -> OperationResponse:
    return OperationResponse(
        id=row.id,
        product_id=row.product_id,
        product_component_id=row.product_component_id,
        name=row.name,
        operation_type=row.operation_type,
        duration_source=row.duration_source,
        duration_days=decimal_text(row.duration_days),
        condition_expr=row.condition_expr,
        sequence_hint=row.sequence_hint,
        is_active=row.is_active,
        materials=materials,
        component_inputs=inputs,
    )


def _material_response(row: OperationMaterial, codes: dict[uuid.UUID, str]) -> OperationMaterialResponse:
    return OperationMaterialResponse(
        id=row.id,
        operation_id=row.operation_id,
        material_id=row.material_id,
        material_code=codes.get(row.material_id),
        quantity_formula=row.quantity_formula,
    )


def _material_codes(session: Session, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    return {
        row.id: row.code
        for row in session.execute(select(Material.id, Material.code).where(Material.id.in_(ids)))
    }


def get_structure(session: Session, product_id: uuid.UUID) -> ProductionStructure:
    product = _product(session, product_id)
    components = list(
        session.scalars(
            select(ProductComponent)
            .where(ProductComponent.parent_product_id == product_id)
            .order_by(ProductComponent.name)
        )
    )
    product_codes = {
        row.id: row.code
        for row in session.execute(
            select(Product.id, Product.code).where(
                Product.id.in_(
                    {c.component_product_id for c in components if c.component_product_id is not None}
                )
            )
        )
    }
    operations = list(
        session.scalars(
            select(ProductionOperation)
            .where(ProductionOperation.product_id == product_id)
            .order_by(ProductionOperation.sequence_hint, ProductionOperation.name, ProductionOperation.id)
        )
    )
    op_ids = {op.id for op in operations}
    consumed = list(
        session.scalars(select(OperationMaterial).where(OperationMaterial.operation_id.in_(op_ids)))
    )
    material_codes = _material_codes(session, {m.material_id for m in consumed})
    inputs = list(
        session.scalars(
            select(OperationComponentInput).where(OperationComponentInput.operation_id.in_(op_ids))
        )
    )
    dependencies = list(
        session.scalars(
            select(OperationDependency)
            .where(
                OperationDependency.predecessor_operation_id.in_(op_ids)
                | OperationDependency.successor_operation_id.in_(op_ids)
            )
            .order_by(
                OperationDependency.predecessor_operation_id, OperationDependency.successor_operation_id
            )
        )
    )
    return ProductionStructure(
        product_id=product.id,
        product_code=product.code,
        product_type=product.product_type,
        components=[_component_response(c, product_codes) for c in components],
        operations=[
            _operation_response(
                op,
                [_material_response(m, material_codes) for m in consumed if m.operation_id == op.id],
                [
                    ComponentInputResponse(
                        id=i.id, operation_id=i.operation_id, product_component_id=i.product_component_id
                    )
                    for i in inputs
                    if i.operation_id == op.id
                ],
            )
            for op in operations
        ],
        dependencies=[
            DependencyResponse(
                id=d.id,
                predecessor_operation_id=d.predecessor_operation_id,
                successor_operation_id=d.successor_operation_id,
            )
            for d in dependencies
        ],
    )


# ------------------------------------------------------------------------------ components
def _component_state(row: ProductComponent) -> dict[str, Any]:
    return {
        "parent_product_id": str(row.parent_product_id),
        "component_product_id": None if row.component_product_id is None else str(row.component_product_id),
        "name": row.name,
        "quantity_formula": row.quantity_formula,
        "is_active": row.is_active,
    }


def create_component(
    session: Session, actor: User, product_id: uuid.UUID, body: ComponentCreate, now: datetime
) -> ComponentResponse:
    def work() -> ComponentResponse:
        _product(session, product_id)
        if body.component_product_id is not None:
            if body.component_product_id == product_id:
                raise _invalid(
                    "component_product_id", "a product cannot contain itself", "INVALID_PRODUCT_STRUCTURE"
                )
            if products_service.get_product_any(session, body.component_product_id) is None:
                raise _invalid("component_product_id", "the product does not exist")
        row = ProductComponent(
            parent_product_id=product_id,
            component_product_id=body.component_product_id,
            name=body.name,
            quantity_formula=body.quantity_formula,
            is_active=body.is_active,
        )
        session.add(row)
        session.flush()
        structure_check.validate_products(session, [product_id])
        audit.record(
            session,
            actor_user_id=actor.id,
            action="COMPONENT_CREATED",
            entity_type=ENTITY_COMPONENT,
            entity_id=row.id,
            before=None,
            after=_component_state(row),
            now=now,
        )
        codes = {} if row.component_product_id is None else _codes(session, {row.component_product_id})
        return _component_response(row, codes)

    return _run(session, work)


def _codes(session: Session, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    return {
        row.id: row.code
        for row in session.execute(select(Product.id, Product.code).where(Product.id.in_(ids)))
    }


def update_component(
    session: Session, actor: User, component_id: uuid.UUID, body: ComponentUpdate, now: datetime
) -> ComponentResponse:
    def work() -> ComponentResponse:
        row = _component(session, component_id)
        before = _component_state(row)
        sent = body.model_fields_set
        for field in ("name", "quantity_formula", "is_active"):
            if field in sent:
                if getattr(body, field) is None:
                    raise _invalid(field, "must not be null")
                setattr(row, field, getattr(body, field))
        session.flush()
        structure_check.validate_products(session, [row.parent_product_id])
        audit.record(
            session,
            actor_user_id=actor.id,
            action="COMPONENT_UPDATED",
            entity_type=ENTITY_COMPONENT,
            entity_id=row.id,
            before=before,
            after=_component_state(row),
            now=now,
        )
        codes = {} if row.component_product_id is None else _codes(session, {row.component_product_id})
        return _component_response(row, codes)

    return _run(session, work)


def delete_component(session: Session, actor: User, component_id: uuid.UUID, now: datetime) -> None:
    def work() -> None:
        row = _component(session, component_id)
        before = _component_state(row)
        parent = row.parent_product_id
        session.delete(row)
        session.flush()
        structure_check.validate_products(session, [parent])
        audit.record(
            session,
            actor_user_id=actor.id,
            action="COMPONENT_DELETED",
            entity_type=ENTITY_COMPONENT,
            entity_id=component_id,
            before=before,
            after=None,
            now=now,
        )

    _run(session, work)


# ------------------------------------------------------------------------------ operations
def _operation_state(row: ProductionOperation) -> dict[str, Any]:
    return {
        "product_id": str(row.product_id),
        "product_component_id": None if row.product_component_id is None else str(row.product_component_id),
        "name": row.name,
        "operation_type": row.operation_type,
        "duration_source": row.duration_source,
        "duration_days": decimal_text(row.duration_days),
        "condition_expr": row.condition_expr,
        "sequence_hint": row.sequence_hint,
        "is_active": row.is_active,
    }


def _check_duration_rules(operation_type: str, duration_source: str, duration_days: Any) -> None:
    """The ``production_operations_check`` constraint, reported as a 422 instead of a database error."""
    if duration_source == "TRANSPORT_RATE" and operation_type != "TRANSPORTATION":
        raise _invalid("duration_source", "TRANSPORT_RATE is only allowed for a TRANSPORTATION operation")
    if duration_source == "TRANSPORT_RATE" and duration_days is not None:
        raise _invalid("duration_days", "must be null when the duration comes from the transport rate")


def _full_operation_response(session: Session, row: ProductionOperation) -> OperationResponse:
    consumed = list(
        session.scalars(select(OperationMaterial).where(OperationMaterial.operation_id == row.id))
    )
    inputs = list(
        session.scalars(select(OperationComponentInput).where(OperationComponentInput.operation_id == row.id))
    )
    codes = _material_codes(session, {m.material_id for m in consumed})
    return _operation_response(
        row,
        [_material_response(m, codes) for m in consumed],
        [
            ComponentInputResponse(
                id=i.id, operation_id=i.operation_id, product_component_id=i.product_component_id
            )
            for i in inputs
        ],
    )


def create_operation(
    session: Session, actor: User, product_id: uuid.UUID, body: OperationCreate, now: datetime
) -> OperationResponse:
    def work() -> OperationResponse:
        _product(session, product_id)
        _check_duration_rules(body.operation_type, body.duration_source, body.duration_days)
        if body.product_component_id is not None:
            component = session.get(ProductComponent, body.product_component_id)
            if component is None or component.parent_product_id != product_id:
                raise _invalid("product_component_id", "must be a component of this product")
            if component.component_product_id is not None:
                raise _invalid(
                    "product_component_id",
                    "operations of a catalog component belong to the component product",
                )
        row = ProductionOperation(
            product_id=product_id,
            product_component_id=body.product_component_id,
            name=body.name,
            operation_type=body.operation_type,
            duration_source=body.duration_source,
            duration_days=body.duration_days,
            condition_expr=body.condition_expr,
            sequence_hint=body.sequence_hint,
            is_active=body.is_active,
        )
        session.add(row)
        session.flush()
        structure_check.validate_products(session, [product_id])
        audit.record(
            session,
            actor_user_id=actor.id,
            action="OPERATION_CREATED",
            entity_type=ENTITY_OPERATION,
            entity_id=row.id,
            before=None,
            after=_operation_state(row),
            now=now,
        )
        return _full_operation_response(session, row)

    return _run(session, work)


def update_operation(
    session: Session, actor: User, operation_id: uuid.UUID, body: OperationUpdate, now: datetime
) -> OperationResponse:
    def work() -> OperationResponse:
        row = _operation(session, operation_id)
        before = _operation_state(row)
        sent = body.model_fields_set
        for field in ("name", "operation_type", "duration_source", "sequence_hint", "is_active"):
            if field in sent:
                if getattr(body, field) is None:
                    raise _invalid(field, "must not be null")
                setattr(row, field, getattr(body, field))
        for field in ("duration_days", "condition_expr"):
            if field in sent:
                setattr(row, field, getattr(body, field))
        if (
            "duration_source" in sent
            and row.duration_source == "TRANSPORT_RATE"
            and "duration_days" not in sent
        ):
            row.duration_days = None  # the rate supplies the duration
        _check_duration_rules(row.operation_type, row.duration_source, row.duration_days)
        session.flush()
        structure_check.validate_products(session, [row.product_id])
        audit.record(
            session,
            actor_user_id=actor.id,
            action="OPERATION_UPDATED",
            entity_type=ENTITY_OPERATION,
            entity_id=row.id,
            before=before,
            after=_operation_state(row),
            now=now,
        )
        return _full_operation_response(session, row)

    return _run(session, work)


def _edge_owners(session: Session, operation_id: uuid.UUID) -> set[uuid.UUID]:
    """Products that own the operation or an operation joined to it by a dependency."""
    owners: set[uuid.UUID] = set()
    ids = {operation_id}
    for dep in session.scalars(
        select(OperationDependency).where(
            (OperationDependency.predecessor_operation_id == operation_id)
            | (OperationDependency.successor_operation_id == operation_id)
        )
    ):
        ids |= {dep.predecessor_operation_id, dep.successor_operation_id}
    owners |= set(
        session.scalars(select(ProductionOperation.product_id).where(ProductionOperation.id.in_(ids)))
    )
    return owners


def delete_operation(session: Session, actor: User, operation_id: uuid.UUID, now: datetime) -> None:
    def work() -> None:
        row = _operation(session, operation_id)
        before = _operation_state(row)
        owners = _edge_owners(session, operation_id)
        session.delete(row)
        session.flush()
        structure_check.validate_products(session, owners)
        audit.record(
            session,
            actor_user_id=actor.id,
            action="OPERATION_DELETED",
            entity_type=ENTITY_OPERATION,
            entity_id=operation_id,
            before=before,
            after=None,
            now=now,
        )

    _run(session, work)


# ---------------------------------------------------------------------------- dependencies
def _dependency_state(row: OperationDependency) -> dict[str, Any]:
    return {
        "predecessor_operation_id": str(row.predecessor_operation_id),
        "successor_operation_id": str(row.successor_operation_id),
    }


def create_dependency(
    session: Session, actor: User, body: DependencyCreate, now: datetime
) -> DependencyResponse:
    def work() -> DependencyResponse:
        if body.predecessor_operation_id == body.successor_operation_id:
            raise InvalidProductStructureError([ErrorDetail("CYCLE", "an operation cannot depend on itself")])
        predecessor = _operation(session, body.predecessor_operation_id)
        successor = _operation(session, body.successor_operation_id)
        duplicate = session.scalar(
            select(OperationDependency.id).where(
                OperationDependency.predecessor_operation_id == predecessor.id,
                OperationDependency.successor_operation_id == successor.id,
            )
        )
        if duplicate is not None:
            raise ConflictError("The dependency already exists.", code="ALREADY_EXISTS")
        row = OperationDependency(
            predecessor_operation_id=predecessor.id, successor_operation_id=successor.id
        )
        session.add(row)
        session.flush()
        structure_check.validate_products(session, {predecessor.product_id, successor.product_id})
        audit.record(
            session,
            actor_user_id=actor.id,
            action="DEPENDENCY_CREATED",
            entity_type=ENTITY_DEPENDENCY,
            entity_id=row.id,
            before=None,
            after=_dependency_state(row),
            now=now,
        )
        return DependencyResponse(
            id=row.id,
            predecessor_operation_id=row.predecessor_operation_id,
            successor_operation_id=row.successor_operation_id,
        )

    return _run(session, work)


def delete_dependency(session: Session, actor: User, dependency_id: uuid.UUID, now: datetime) -> None:
    def work() -> None:
        row = session.get(OperationDependency, dependency_id, populate_existing=True)
        if row is None:
            raise _NotFound("Dependency")
        before = _dependency_state(row)
        owners = set(
            session.scalars(
                select(ProductionOperation.product_id).where(
                    ProductionOperation.id.in_({row.predecessor_operation_id, row.successor_operation_id})
                )
            )
        )
        session.delete(row)
        session.flush()
        structure_check.validate_products(session, owners)
        audit.record(
            session,
            actor_user_id=actor.id,
            action="DEPENDENCY_DELETED",
            entity_type=ENTITY_DEPENDENCY,
            entity_id=dependency_id,
            before=before,
            after=None,
            now=now,
        )

    _run(session, work)


# ------------------------------------------------------------------------ component inputs
def _input_state(row: OperationComponentInput) -> dict[str, Any]:
    return {"operation_id": str(row.operation_id), "product_component_id": str(row.product_component_id)}


def create_component_input(
    session: Session, actor: User, operation_id: uuid.UUID, body: ComponentInputCreate, now: datetime
) -> ComponentInputResponse:
    def work() -> ComponentInputResponse:
        operation = _operation(session, operation_id)
        if session.get(ProductComponent, body.product_component_id) is None:
            raise _invalid("product_component_id", "the component does not exist")
        duplicate = session.scalar(
            select(OperationComponentInput.id).where(
                OperationComponentInput.operation_id == operation_id,
                OperationComponentInput.product_component_id == body.product_component_id,
            )
        )
        if duplicate is not None:
            raise ConflictError("The component input already exists.", code="ALREADY_EXISTS")
        row = OperationComponentInput(
            operation_id=operation_id, product_component_id=body.product_component_id
        )
        session.add(row)
        session.flush()
        structure_check.validate_products(session, [operation.product_id])
        audit.record(
            session,
            actor_user_id=actor.id,
            action="COMPONENT_INPUT_CREATED",
            entity_type=ENTITY_INPUT,
            entity_id=row.id,
            before=None,
            after=_input_state(row),
            now=now,
        )
        return ComponentInputResponse(
            id=row.id, operation_id=row.operation_id, product_component_id=row.product_component_id
        )

    return _run(session, work)


def delete_component_input(session: Session, actor: User, input_id: uuid.UUID, now: datetime) -> None:
    def work() -> None:
        row = session.get(OperationComponentInput, input_id, populate_existing=True)
        if row is None:
            raise _NotFound("Component input")
        before = _input_state(row)
        operation = _operation(session, row.operation_id)
        session.delete(row)
        session.flush()
        structure_check.validate_products(session, [operation.product_id])
        audit.record(
            session,
            actor_user_id=actor.id,
            action="COMPONENT_INPUT_DELETED",
            entity_type=ENTITY_INPUT,
            entity_id=input_id,
            before=before,
            after=None,
            now=now,
        )

    _run(session, work)


# ------------------------------------------------------------------------ operation materials
def _op_material_state(row: OperationMaterial) -> dict[str, Any]:
    return {
        "operation_id": str(row.operation_id),
        "material_id": str(row.material_id),
        "quantity_formula": row.quantity_formula,
    }


def create_operation_material(
    session: Session, actor: User, operation_id: uuid.UUID, body: OperationMaterialCreate, now: datetime
) -> OperationMaterialResponse:
    def work() -> OperationMaterialResponse:
        operation = _operation(session, operation_id)
        if session.get(Material, body.material_id) is None:
            raise _invalid("material_id", "the material does not exist")
        duplicate = session.scalar(
            select(OperationMaterial.id).where(
                OperationMaterial.operation_id == operation_id,
                OperationMaterial.material_id == body.material_id,
            )
        )
        if duplicate is not None:
            raise ConflictError("The operation already uses this material.", code="ALREADY_EXISTS")
        row = OperationMaterial(
            operation_id=operation_id, material_id=body.material_id, quantity_formula=body.quantity_formula
        )
        session.add(row)
        session.flush()
        structure_check.validate_products(session, [operation.product_id])
        audit.record(
            session,
            actor_user_id=actor.id,
            action="OPERATION_MATERIAL_CREATED",
            entity_type=ENTITY_OPERATION_MATERIAL,
            entity_id=row.id,
            before=None,
            after=_op_material_state(row),
            now=now,
        )
        return _material_response(row, _material_codes(session, {row.material_id}))

    return _run(session, work)


def update_operation_material(
    session: Session, actor: User, item_id: uuid.UUID, body: OperationMaterialUpdate, now: datetime
) -> OperationMaterialResponse:
    def work() -> OperationMaterialResponse:
        row = session.get(OperationMaterial, item_id, populate_existing=True)
        if row is None:
            raise _NotFound("Operation material")
        before = _op_material_state(row)
        operation = _operation(session, row.operation_id)
        row.quantity_formula = body.quantity_formula
        session.flush()
        structure_check.validate_products(session, [operation.product_id])
        audit.record(
            session,
            actor_user_id=actor.id,
            action="OPERATION_MATERIAL_UPDATED",
            entity_type=ENTITY_OPERATION_MATERIAL,
            entity_id=row.id,
            before=before,
            after=_op_material_state(row),
            now=now,
        )
        return _material_response(row, _material_codes(session, {row.material_id}))

    return _run(session, work)


def delete_operation_material(session: Session, actor: User, item_id: uuid.UUID, now: datetime) -> None:
    def work() -> None:
        row = session.get(OperationMaterial, item_id, populate_existing=True)
        if row is None:
            raise _NotFound("Operation material")
        before = _op_material_state(row)
        operation = _operation(session, row.operation_id)
        session.delete(row)
        session.flush()
        structure_check.validate_products(session, [operation.product_id])
        audit.record(
            session,
            actor_user_id=actor.id,
            action="OPERATION_MATERIAL_DELETED",
            entity_type=ENTITY_OPERATION_MATERIAL,
            entity_id=item_id,
            before=before,
            after=None,
            now=now,
        )

    _run(session, work)
