"""The PLACEHOLDER table and chair example of docs/phase1/02-bom-operations-dag.md.

All numbers are placeholder data (D-08). Component and operation ids are chosen so that the
node key of the table fabrication (``c1-table/T1``) sorts before the chair fabrication
(``c2-chair/C1``), which is what makes the documented critical path (T1, F1, F2, F3) the
deterministic choice.
"""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal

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
from app.modules.production.domain.planning import PlanningResult, plan_quotation
from app.modules.production.domain.working_calendar import WorkingCalendar

D = Decimal
ONE, TWO, THREE, ZERO, HUNDRED, FIVE_HUNDRED = D(1), D(2), D(3), D(0), D(100), D(500)

ROOT = "INTERIOR_STUDY"
PARAMS: dict[str, Decimal | bool] = {"table_width": D(1200)}

KEY_T1 = "c1-table/T1"
KEY_C1 = "c2-chair/C1"
KEY_F1, KEY_F2, KEY_F3 = "F1", "F2", "F3"
KEY_P_TABLE = "procurement:WOOD_TABLE"
KEY_P_CHAIR = "procurement:WOOD_CHAIR"
KEY_P_FASTENERS = "procurement:FASTENERS"

# 2026-11-25 is a Wednesday.
WEDNESDAY = date(2026, 11, 25)


def catalog(
    *,
    chair_quantity: str = "1",
    packaging_days: Decimal | None = ONE,
) -> Catalog:
    interior = Product(
        id=ROOT,
        code="INTERIOR_STUDY",
        product_type=ProductType.SELLABLE,
        components=(
            Component("c1-table", "table", "TABLE", "1"),
            Component("c2-chair", "chair", "CHAIR", chair_quantity),
        ),
        operations=(
            Operation(
                "F1",
                "Final assembly",
                OperationType.ASSEMBLY,
                D(1),
                materials=(OperationMaterial("FASTENERS", "16"),),
                component_input_ids=("c1-table", "c2-chair"),
            ),
            Operation("F2", "Packaging", OperationType.PACKAGING, packaging_days),
            Operation(
                "F3",
                "Transportation",
                OperationType.TRANSPORTATION,
                None,
                duration_source=DurationSource.TRANSPORT_RATE,
            ),
        ),
    )
    table = Product(
        id="TABLE",
        code="TABLE",
        product_type=ProductType.COMPONENT,
        operations=(
            Operation(
                "T1",
                "Table fabrication",
                OperationType.FABRICATION,
                D(5),
                materials=(OperationMaterial("WOOD_TABLE", "p.table_width * 0.01"),),
            ),
        ),
    )
    chair = Product(
        id="CHAIR",
        code="CHAIR",
        product_type=ProductType.COMPONENT,
        operations=(
            Operation(
                "C1",
                "Chair fabrication",
                OperationType.FABRICATION,
                D(3),
                materials=(OperationMaterial("WOOD_CHAIR", "4"),),
            ),
        ),
    )
    return Catalog(
        products=(interior, table, chair),
        dependencies=(Dependency("F1", "F2"), Dependency("F2", "F3")),
    )


def materials(
    *,
    table: Decimal = HUNDRED,
    chair: Decimal = ZERO,
    fasteners: Decimal = FIVE_HUNDRED,
    table_reserved: Decimal = ZERO,
    chair_lead: Decimal | None = TWO,
) -> dict[str, MaterialInfo]:
    return {
        "WOOD_TABLE": MaterialInfo("WOOD_TABLE", "WOOD_TABLE", table, table_reserved, D(3)),
        "WOOD_CHAIR": MaterialInfo("WOOD_CHAIR", "WOOD_CHAIR", chair, D(0), chair_lead),
        "FASTENERS": MaterialInfo("FASTENERS", "FASTENERS", fasteners, D(0), D(1)),
    }


def plan(
    stock: Mapping[str, MaterialInfo] | None = None,
    *,
    cat: Catalog | None = None,
    transport: Decimal | None = THREE,
    fallbacks: Mapping[OperationType, Decimal] | None = None,
    calculation_date: date = WEDNESDAY,
    calendar: WorkingCalendar | None = None,
) -> PlanningResult:
    return plan_quotation(
        cat or catalog(),
        ROOT,
        PARAMS,
        stock or materials(),
        calendar or WorkingCalendar(),
        calculation_date,
        transport_duration_days=transport,
        fallbacks=fallbacks,
    )


def window(result: PlanningResult, key: str) -> tuple[Decimal | None, Decimal | None]:
    node = result.schedule.node_by_key[key]
    return node.es, node.ef
