"""The repository adapter against the real PostgreSQL test database (rows of the placeholder example)."""

import uuid
from collections.abc import Iterator
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.modules.materials.models import Material
from app.modules.production.domain.errors import PlanningDataError
from app.modules.production.domain.expansion import validate_product
from app.modules.production.domain.model import EstimateStatus, OperationType, ProductType
from app.modules.production.domain.planning import plan_quotation
from app.modules.production.domain.working_calendar import WorkingCalendar
from app.modules.production.models import (
    OperationComponentInput,
    OperationDependency,
    OperationMaterial,
    ProductComponent,
    ProductionOperation,
)
from app.modules.production.repository import ProductionRepository
from app.modules.products.models import Product

D = Decimal


def u(n: int) -> uuid.UUID:
    return uuid.UUID(int=n)


INTERIOR, TABLE, CHAIR, OTHER = u(0x10), u(0x11), u(0x12), u(0x13)
C_TABLE, C_CHAIR = u(0x21), u(0x22)
T1, C1, F1, F2, F3, O1 = u(0x31), u(0x32), u(0x33), u(0x34), u(0x35), u(0x36)
WOOD_TABLE, WOOD_CHAIR, FASTENERS = u(0x41), u(0x42), u(0x43)


@pytest.fixture
def session(migrated_engine: Engine) -> Iterator[Session]:
    """A session whose changes are rolled back, so tests do not leak rows into each other."""
    with Session(migrated_engine) as s:
        yield s
        s.rollback()


def insert_placeholder_example(s: Session) -> None:
    s.add_all(
        [
            Product(
                id=INTERIOR, code="INTERIOR_STUDY", name="Interior study", inventor_template_id="tpl-interior"
            ),
            Product(id=TABLE, code="TABLE", name="Table", product_type="COMPONENT"),
            Product(id=CHAIR, code="CHAIR", name="Chair", product_type="COMPONENT"),
            Product(id=OTHER, code="OTHER", name="Unrelated", product_type="COMPONENT"),
            Material(
                id=WOOD_TABLE,
                code="WOOD_TABLE",
                name="Wood table",
                unit="kg",
                on_hand_quantity=D(100),
                procurement_lead_time_days=D(3),
            ),
            Material(
                id=WOOD_CHAIR,
                code="WOOD_CHAIR",
                name="Wood chair",
                unit="kg",
                on_hand_quantity=D(0),
                procurement_lead_time_days=D(2),
            ),
            Material(
                id=FASTENERS,
                code="FASTENERS",
                name="Fasteners",
                unit="unit",
                on_hand_quantity=D(500),
                reserved_quantity=D(20),
                procurement_lead_time_days=D(1),
            ),
        ]
    )
    s.flush()
    s.add_all(
        [
            ProductComponent(
                id=C_TABLE,
                parent_product_id=INTERIOR,
                component_product_id=TABLE,
                name="table",
                quantity_formula="1",
            ),
            ProductComponent(
                id=C_CHAIR,
                parent_product_id=INTERIOR,
                component_product_id=CHAIR,
                name="chair",
                quantity_formula="1",
            ),
        ]
    )
    s.add_all(
        [
            ProductionOperation(
                id=T1,
                product_id=TABLE,
                name="Table fabrication",
                operation_type="FABRICATION",
                duration_days=D(5),
            ),
            ProductionOperation(
                id=C1,
                product_id=CHAIR,
                name="Chair fabrication",
                operation_type="FABRICATION",
                duration_days=D(3),
            ),
            ProductionOperation(
                id=F1,
                product_id=INTERIOR,
                name="Final assembly",
                operation_type="ASSEMBLY",
                duration_days=D(1),
            ),
            ProductionOperation(
                id=F2, product_id=INTERIOR, name="Packaging", operation_type="PACKAGING", duration_days=D(1)
            ),
            ProductionOperation(
                id=F3,
                product_id=INTERIOR,
                name="Transportation",
                operation_type="TRANSPORTATION",
                duration_source="TRANSPORT_RATE",
            ),
            ProductionOperation(
                id=O1, product_id=OTHER, name="Other op", operation_type="FABRICATION", duration_days=D(1)
            ),
        ]
    )
    s.flush()
    s.add_all(
        [
            OperationDependency(predecessor_operation_id=F1, successor_operation_id=F2),
            OperationDependency(predecessor_operation_id=F2, successor_operation_id=F3),
            OperationComponentInput(operation_id=F1, product_component_id=C_TABLE),
            OperationComponentInput(operation_id=F1, product_component_id=C_CHAIR),
            OperationMaterial(
                operation_id=T1, material_id=WOOD_TABLE, quantity_formula="p.table_width * 0.01"
            ),
            OperationMaterial(operation_id=C1, material_id=WOOD_CHAIR, quantity_formula="4"),
            OperationMaterial(operation_id=F1, material_id=FASTENERS, quantity_formula="16"),
        ]
    )
    s.flush()


def test_loads_the_placeholder_catalog(session: Session) -> None:
    insert_placeholder_example(session)
    catalog = ProductionRepository(session).load_catalog(INTERIOR)

    assert [p.code for p in catalog.products] == [
        "CHAIR",
        "INTERIOR_STUDY",
        "TABLE",
    ]  # OTHER is not reachable
    by_code = {p.code: p for p in catalog.products}
    assert by_code["INTERIOR_STUDY"].product_type is ProductType.SELLABLE
    assert by_code["TABLE"].product_type is ProductType.COMPONENT
    assert [c.name for c in by_code["INTERIOR_STUDY"].components] == ["chair", "table"]
    ops = {op.name: op for p in catalog.products for op in p.operations}
    assert set(ops) == {
        "Table fabrication",
        "Chair fabrication",
        "Final assembly",
        "Packaging",
        "Transportation",
    }
    assert ops["Table fabrication"].duration_days == D(5)
    assert ops["Table fabrication"].materials[0].quantity_formula == "p.table_width * 0.01"
    assert ops["Final assembly"].component_input_ids == (str(C_TABLE), str(C_CHAIR))
    assert ops["Transportation"].duration_days is None
    assert ops["Transportation"].duration_source.value == "TRANSPORT_RATE"
    assert ops["Transportation"].operation_type is OperationType.TRANSPORTATION
    assert {(d.predecessor_id, d.successor_id) for d in catalog.dependencies} == {
        (str(F1), str(F2)),
        (str(F2), str(F3)),
    }
    assert catalog.foreign_operations == {}
    assert validate_product(catalog, str(INTERIOR), frozenset({"table_width"})) == ()


def test_end_to_end_plan_from_database_rows(session: Session) -> None:
    insert_placeholder_example(session)
    repo = ProductionRepository(session)
    catalog = repo.load_catalog(INTERIOR)
    stock = repo.load_materials_for(catalog)
    assert set(stock) == {str(WOOD_TABLE), str(WOOD_CHAIR), str(FASTENERS)}
    assert stock[str(FASTENERS)].reserved_quantity == D(20)

    result = plan_quotation(
        catalog,
        str(INTERIOR),
        {"table_width": D(1200)},
        stock,
        WorkingCalendar(),
        date(2026, 11, 25),
        transport_duration_days=D(3),
    )
    assert result.estimate_status is EstimateStatus.AVAILABLE
    assert result.schedule.total_days == D(10)
    assert result.delivery_date == date(2026, 12, 8)
    by_code = {r.material_code: r for r in result.requirements}
    assert (by_code["WOOD_TABLE"].required, by_code["WOOD_TABLE"].missing) == (D(12), D(0))
    assert (by_code["WOOD_CHAIR"].required, by_code["WOOD_CHAIR"].missing) == (D(4), D(4))
    assert (by_code["FASTENERS"].available, by_code["FASTENERS"].planned) == (D(480), D(16))
    names = {n.key: n.name for n in result.schedule.nodes}
    assert [names[k] for k in result.schedule.critical_path] == [
        "Table fabrication",
        "Final assembly",
        "Packaging",
        "Transportation",
    ]
    assert "Procurement WOOD_CHAIR" in names.values()


def test_a_dependency_to_another_product_is_reported_as_cross_product(session: Session) -> None:
    insert_placeholder_example(session)
    session.add(OperationDependency(predecessor_operation_id=T1, successor_operation_id=O1))
    session.flush()
    catalog = ProductionRepository(session).load_catalog(INTERIOR)
    assert catalog.foreign_operations == {str(O1): str(OTHER)}
    issues = validate_product(catalog, str(INTERIOR), None)
    assert [i.code.value for i in issues] == ["CROSS_PRODUCT_EDGE"]


def test_inactive_operation_and_inactive_component_are_loaded_but_flagged(session: Session) -> None:
    insert_placeholder_example(session)
    session.get(ProductionOperation, F2).is_active = False  # type: ignore[union-attr]
    session.get(ProductComponent, C_CHAIR).is_active = False  # type: ignore[union-attr]
    session.flush()
    catalog = ProductionRepository(session).load_catalog(INTERIOR)
    interior = next(p for p in catalog.products if p.code == "INTERIOR_STUDY")
    assert next(op for op in interior.operations if op.name == "Packaging").is_active is False
    assert next(c for c in interior.components if c.name == "chair").is_active is False
    assert "CHAIR" not in [p.code for p in catalog.products]  # not followed through an inactive component
    assert "ORPHAN_EDGE" in [i.code.value for i in validate_product(catalog, str(INTERIOR), None)]


def test_missing_product_raises_a_planning_error(session: Session) -> None:
    with pytest.raises(PlanningDataError) as err:
        ProductionRepository(session).load_catalog(u(0x999))
    assert err.value.code == "PRODUCT_NOT_FOUND"


def test_load_materials_handles_empty_input_and_unknown_ids(session: Session) -> None:
    repo = ProductionRepository(session)
    assert repo.load_materials([]) == {}
    assert repo.load_materials([str(u(0x777))]) == {}
