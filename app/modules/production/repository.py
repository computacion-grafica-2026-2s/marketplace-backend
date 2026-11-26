"""Thin read-only adapter: loads the planning domain structures from the database tables.

It reads ``products``, ``product_components``, ``production_operations``,
``operation_dependencies``, ``operation_component_inputs``, ``operation_materials`` and
``materials`` and converts rows to the frozen dataclasses of ``production.domain``. It never
writes, and it contains no planning logic. Database UUIDs become ``str`` ids in the domain.

Reading ``products`` and ``materials`` models directly is the documented exception for the
adapter of the planning engine (the architecture lets ``production`` depend on ``materials`` and
``products``). Transport rates and prices are not read here: the caller supplies the transport
duration and material prices from the ``materials`` module's service.

Loading rules: every component row is loaded (active or not, the domain ignores inactive
ones), but only products reachable through *active* catalog components are followed. Operations
are loaded whether active or not, so that rule V3 can name an edge to an inactive operation.
A dependency whose other end belongs to a product outside the loaded set is reported through
``Catalog.foreign_operations`` so that rule V4 can recognize it.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.materials.models import Material
from app.modules.production.domain.errors import PlanningDataError
from app.modules.production.domain.model import (
    Catalog,
    Component,
    Dependency,
    DurationSource,
    MaterialInfo,
    Operation,
    OperationMaterial,
    OperationType,
    Product,
    ProductType,
)
from app.modules.production.models import (
    OperationComponentInput,
    OperationDependency,
    ProductComponent,
    ProductionOperation,
)
from app.modules.production.models import OperationMaterial as OperationMaterialRow
from app.modules.products.models import Product as ProductRow


class ProductionRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def load_catalog(self, root_product_id: uuid.UUID) -> Catalog:
        """Load ``root_product_id`` and every product reachable through its active components."""
        session = self._session
        loaded: dict[uuid.UUID, ProductRow] = {}
        component_rows: list[ProductComponent] = []
        frontier: set[uuid.UUID] = {root_product_id}
        while frontier:
            for product in session.scalars(select(ProductRow).where(ProductRow.id.in_(frontier))):
                loaded[product.id] = product
            if root_product_id not in loaded:
                raise PlanningDataError("PRODUCT_NOT_FOUND", "the product does not exist")
            rows = session.scalars(
                select(ProductComponent).where(ProductComponent.parent_product_id.in_(frontier))
            ).all()
            component_rows.extend(rows)
            frontier = {
                row.component_product_id
                for row in rows
                if row.is_active
                and row.component_product_id is not None
                and row.component_product_id not in loaded
            }

        operations = session.scalars(
            select(ProductionOperation).where(ProductionOperation.product_id.in_(loaded))
        ).all()
        operation_ids = {op.id for op in operations}
        dependency_rows = session.scalars(
            select(OperationDependency).where(
                OperationDependency.predecessor_operation_id.in_(operation_ids)
                | OperationDependency.successor_operation_id.in_(operation_ids)
            )
        ).all()
        outside = {
            end
            for dep in dependency_rows
            for end in (dep.predecessor_operation_id, dep.successor_operation_id)
            if end not in operation_ids
        }
        foreign = (
            {
                str(op_id): str(product_id)
                for op_id, product_id in session.execute(
                    select(ProductionOperation.id, ProductionOperation.product_id).where(
                        ProductionOperation.id.in_(outside)
                    )
                )
            }
            if outside
            else {}
        )
        inputs: dict[uuid.UUID, list[uuid.UUID]] = {}
        for row in session.scalars(
            select(OperationComponentInput).where(OperationComponentInput.operation_id.in_(operation_ids))
        ):
            inputs.setdefault(row.operation_id, []).append(row.product_component_id)
        consumed: dict[uuid.UUID, list[OperationMaterialRow]] = {}
        for item in session.scalars(
            select(OperationMaterialRow).where(OperationMaterialRow.operation_id.in_(operation_ids))
        ):
            consumed.setdefault(item.operation_id, []).append(item)

        domain_ops: dict[uuid.UUID, list[Operation]] = {}
        for op in sorted(operations, key=lambda o: (o.sequence_hint, o.name, str(o.id))):
            domain_ops.setdefault(op.product_id, []).append(
                Operation(
                    id=str(op.id),
                    name=op.name,
                    operation_type=OperationType(op.operation_type),
                    duration_days=op.duration_days,
                    duration_source=DurationSource(op.duration_source),
                    condition_expr=op.condition_expr,
                    is_active=op.is_active,
                    component_id=None if op.product_component_id is None else str(op.product_component_id),
                    materials=tuple(
                        OperationMaterial(str(m.material_id), m.quantity_formula)
                        for m in sorted(consumed.get(op.id, ()), key=lambda m: str(m.material_id))
                    ),
                    component_input_ids=tuple(sorted(str(c) for c in inputs.get(op.id, ()))),
                )
            )
        domain_components: dict[uuid.UUID, list[Component]] = {}
        for comp in sorted(component_rows, key=lambda c: (c.name, str(c.id))):
            domain_components.setdefault(comp.parent_product_id, []).append(
                Component(
                    id=str(comp.id),
                    name=comp.name,
                    component_product_id=(
                        None if comp.component_product_id is None else str(comp.component_product_id)
                    ),
                    quantity_formula=comp.quantity_formula,
                    is_active=comp.is_active,
                )
            )
        products = tuple(
            Product(
                id=str(product.id),
                code=product.code,
                product_type=ProductType(product.product_type),
                components=tuple(domain_components.get(product.id, ())),
                operations=tuple(domain_ops.get(product.id, ())),
            )
            for product in sorted(loaded.values(), key=lambda p: p.code)
        )
        dependencies = tuple(
            sorted(
                (
                    Dependency(str(d.predecessor_operation_id), str(d.successor_operation_id))
                    for d in dependency_rows
                ),
                key=lambda d: (d.predecessor_id, d.successor_id),
            )
        )
        return Catalog(products, dependencies, foreign)

    def load_materials(self, material_ids: Iterable[str]) -> dict[str, MaterialInfo]:
        """Stock and lead time for the given material ids (``str`` of the UUIDs)."""
        ids = {uuid.UUID(m) for m in material_ids}
        if not ids:
            return {}
        result: dict[str, MaterialInfo] = {}
        for row in self._session.scalars(select(Material).where(Material.id.in_(ids))):
            lead: Decimal | None = row.procurement_lead_time_days
            result[str(row.id)] = MaterialInfo(
                id=str(row.id),
                code=row.code,
                on_hand_quantity=row.on_hand_quantity,
                reserved_quantity=row.reserved_quantity,
                procurement_lead_time_days=lead,
                is_active=row.is_active,
            )
        return result

    def load_materials_for(self, catalog: Catalog) -> dict[str, MaterialInfo]:
        """Materials used by any operation of the catalog."""
        return self.load_materials(
            m.material_id for p in catalog.products for op in p.operations for m in op.materials
        )
