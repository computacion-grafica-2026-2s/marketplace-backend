"""Worked examples E1 to E6 of docs/phase2/01-requirements-and-pricing.md and expansion rules."""

from decimal import Decimal

import pytest

from app.modules.production.domain.errors import FormulaError, PlanningDataError
from app.modules.production.domain.expansion import expand_product
from app.modules.production.domain.model import (
    Catalog,
    Component,
    Dependency,
    MaterialInfo,
    Operation,
    OperationMaterial,
    OperationType,
    Product,
    ProductType,
)
from app.modules.production.domain.requirements import build_schedule_graph, compute_requirements
from tests.production.placeholder import (
    KEY_C1,
    KEY_F1,
    KEY_P_CHAIR,
    PARAMS,
    ROOT,
    catalog,
    materials,
    plan,
)

D = Decimal


def rows(result: object) -> dict[str, tuple[Decimal, Decimal, Decimal]]:
    """material code to (required, planned, missing)."""
    return {r.material_code: (r.required, r.planned, r.missing) for r in result.requirements}  # type: ignore[attr-defined]


def triple(t: tuple[str, str, str]) -> tuple[Decimal, Decimal, Decimal]:
    return (D(t[0]), D(t[1]), D(t[2]))


def test_e1_all_available() -> None:
    got = rows(plan(materials(table=D(100), chair=D(10), fasteners=D(500))))
    assert got == {
        "WOOD_TABLE": triple(("12", "12", "0")),
        "WOOD_CHAIR": triple(("4", "4", "0")),
        "FASTENERS": triple(("16", "16", "0")),
    }


def test_e2_none_available() -> None:
    got = rows(plan(materials(table=D(0), chair=D(0), fasteners=D(0))))
    assert got == {
        "WOOD_TABLE": triple(("12", "0", "12")),
        "WOOD_CHAIR": triple(("4", "0", "4")),
        "FASTENERS": triple(("16", "0", "16")),
    }


def test_e3_partial() -> None:
    got = rows(plan(materials(table=D(100), chair=D("1.5"), fasteners=D(500))))
    assert got == {
        "WOOD_TABLE": triple(("12", "12", "0")),
        "WOOD_CHAIR": triple(("4", "1.5", "2.5")),
        "FASTENERS": triple(("16", "16", "0")),
    }


def test_e4_reserved_stock_is_excluded() -> None:
    result = plan(materials(table=D(100), table_reserved=D(95), chair=D(10), fasteners=D(500)))
    assert rows(result) == {
        "WOOD_TABLE": triple(("12", "5", "7")),
        "WOOD_CHAIR": triple(("4", "4", "0")),
        "FASTENERS": triple(("16", "16", "0")),
    }
    [table] = [r for r in result.requirements if r.material_code == "WOOD_TABLE"]
    assert table.available == D(5)


def test_available_is_never_negative() -> None:
    stock = {
        "M": MaterialInfo("M", "M", D(5), D(8), None),  # reserved above on-hand cannot happen in the DB
    }
    cat = _shared_material_catalog(D(1), D(1))
    graph = expand_product(cat, "P", {})
    [row] = compute_requirements(graph, {}, stock)
    assert row.available == D(0) and row.planned == D(0) and row.missing == D(2)


def _shared_material_catalog(first: Decimal, second: Decimal) -> Catalog:
    pkg = Operation(
        "B",
        "Packaging",
        OperationType.PACKAGING,
        D(1),
        materials=(OperationMaterial("M", str(second)),),
    )
    asm = Operation(
        "A", "Assembly", OperationType.ASSEMBLY, D(1), materials=(OperationMaterial("M", str(first)),)
    )
    trn = Operation("C", "Transport", OperationType.TRANSPORTATION, D(1))
    product = Product("P", "P", ProductType.SELLABLE, operations=(asm, pkg, trn))
    return Catalog((product,), (Dependency("A", "B"), Dependency("B", "C")))


def test_e5_shared_material_is_aggregated_before_comparing_with_stock() -> None:
    cat = _shared_material_catalog(D(3), D(5))
    graph = expand_product(cat, "P", {})
    stock = {"M": MaterialInfo("M", "M", D(6), D(0), D(2))}
    [row] = compute_requirements(graph, {}, stock)
    assert (row.required, row.available, row.planned, row.missing) == (D(8), D(6), D(6), D(2))
    # Evaluating each operation on its own against the full stock would give 0 missing.
    assert max(D(0), D(3) - D(6)) + max(D(0), D(5) - D(6)) == D(0)
    # One procurement node, 2 days, precedes both consumers.
    sg = build_schedule_graph(graph, (row,))
    procurement = [n for n in sg.nodes if n.node_type is OperationType.PROCUREMENT]
    assert [n.duration_days for n in procurement] == [D(2)]
    assert {e for e in sg.edges if e[0] == procurement[0].key} == {
        (procurement[0].key, "A"),
        (procurement[0].key, "B"),
    }


def test_e6_component_multiplicity_is_applied_once_to_demand_and_never_to_duration() -> None:
    result = plan(materials(chair=D(0)), cat=catalog(chair_quantity="4"))
    assert rows(result)["WOOD_CHAIR"] == triple(("16", "0", "16"))  # 4 x 4
    sch = result.schedule.node_by_key
    assert sch[KEY_C1].duration_days == D(3)  # not 12
    assert sch[KEY_P_CHAIR].duration_days == D(2)
    assert result.schedule.total_days == D(10)
    assert result.graph.nodes_by_key[KEY_C1].multiplicity == D(4)


def test_nested_multiplicities_multiply() -> None:
    leg = Product(
        "LEG",
        "LEG",
        ProductType.COMPONENT,
        operations=(
            Operation("L1", "Leg", OperationType.FABRICATION, D(1), materials=(OperationMaterial("W", "2"),)),
        ),
    )
    frame = Product(
        "FRAME",
        "FRAME",
        ProductType.COMPONENT,
        components=(Component("legs", "legs", "LEG", "p.legs"),),
        operations=(Operation("FR", "Frame", OperationType.ASSEMBLY, D(1), component_input_ids=("legs",)),),
    )
    top = Product(
        "P",
        "P",
        ProductType.SELLABLE,
        components=(Component("frames", "frames", "FRAME", "3"),),
        operations=(
            Operation("PK", "Pack", OperationType.PACKAGING, D(1), component_input_ids=("frames",)),
            Operation("TR", "Ship", OperationType.TRANSPORTATION, D(1)),
        ),
    )
    cat = Catalog((top, frame, leg), (Dependency("PK", "TR"),))
    graph = expand_product(cat, "P", {"legs": D(4)})
    assert graph.nodes_by_key["frames/legs/L1"].multiplicity == D(12)
    [row] = compute_requirements(graph, {"legs": D(4)}, {"W": MaterialInfo("W", "W", D(0), D(0), D(1))})
    assert row.required == D(24)  # 2 x 4 x 3
    assert ("frames/legs/L1", "frames/FR") in graph.edges and ("frames/FR", "PK") in graph.edges


def test_same_component_used_twice_gives_two_instances() -> None:
    leg = Product(
        "LEG",
        "LEG",
        ProductType.COMPONENT,
        operations=(Operation("L1", "Leg", OperationType.FABRICATION, D(2)),),
    )
    top = Product(
        "P",
        "P",
        ProductType.SELLABLE,
        components=(Component("left", "left", "LEG"), Component("right", "right", "LEG")),
        operations=(
            Operation("PK", "Pack", OperationType.PACKAGING, D(1), component_input_ids=("left", "right")),
            Operation("TR", "Ship", OperationType.TRANSPORTATION, D(1)),
        ),
    )
    graph = expand_product(Catalog((top, leg), (Dependency("PK", "TR"),)), "P", {})
    assert [n.key for n in graph.nodes] == ["PK", "TR", "left/L1", "right/L1"]


def test_zero_multiplicity_removes_the_component_and_reconnects() -> None:
    result = plan(materials(chair=D(0)), cat=catalog(chair_quantity="p.table_width - 1200"))
    assert KEY_C1 not in result.graph.nodes_by_key
    assert result.graph.skipped_keys == (KEY_C1,)
    assert not any(r.material_code == "WOOD_CHAIR" for r in result.requirements)
    assert result.schedule.total_days == D(10)  # table chain only: 5 + 1 + 1 + 3


def test_skipped_operation_does_not_consume_material() -> None:
    op_a = Operation(
        "A",
        "A",
        OperationType.FABRICATION,
        D(1),
        condition_expr="p.on",
        materials=(OperationMaterial("M", "7"),),
    )
    op_b = Operation("B", "B", OperationType.PACKAGING, D(1))
    op_c = Operation("C", "C", OperationType.TRANSPORTATION, D(1))
    cat = Catalog(
        (Product("P", "P", ProductType.SELLABLE, operations=(op_a, op_b, op_c)),),
        (Dependency("A", "B"), Dependency("B", "C")),
    )
    stock = {"M": MaterialInfo("M", "M", D(0), D(0), D(1))}
    assert compute_requirements(expand_product(cat, "P", {"on": False}), {"on": False}, stock) == ()
    [row] = compute_requirements(expand_product(cat, "P", {"on": True}), {"on": True}, stock)
    assert row.required == D(7)


def test_procurement_precedes_every_consumer_of_a_material() -> None:
    result = plan(materials(chair=D(0)))
    edges = set(result.schedule_graph.edges)
    assert (KEY_P_CHAIR, KEY_C1) in edges
    assert (KEY_P_CHAIR, KEY_F1) not in edges


def test_no_procurement_node_without_missing_quantity() -> None:
    result = plan(materials(chair=D(4)))  # exactly enough
    assert [n for n in result.schedule_graph.nodes if n.node_type is OperationType.PROCUREMENT] == []


def test_transport_duration_comes_from_the_destination_rate() -> None:
    result = plan(materials(chair=D(10)), transport=D("2.5"))
    assert result.graph.nodes_by_key["F3"].duration_days == D("2.5")
    assert result.schedule.total_days == D("9.5")
    assert result.delivery_date is not None


def test_missing_or_inactive_material_fails_with_a_safe_reason() -> None:
    cat = catalog()
    graph = expand_product(cat, ROOT, PARAMS)
    stock = materials()
    del stock["FASTENERS"]
    with pytest.raises(PlanningDataError) as err:
        compute_requirements(graph, PARAMS, stock)
    assert err.value.code == "MATERIAL_NOT_FOUND"
    stock = materials()
    stock["FASTENERS"] = MaterialInfo("FASTENERS", "FASTENERS", D(1), D(0), D(1), is_active=False)
    with pytest.raises(PlanningDataError) as err:
        compute_requirements(graph, PARAMS, stock)
    assert err.value.code == "MATERIAL_INACTIVE"


def test_failed_formula_fails_the_calculation() -> None:
    with pytest.raises(FormulaError):
        plan(materials(), cat=catalog(chair_quantity="1 / 0"))
    with pytest.raises(FormulaError):  # negative multiplicity
        plan(materials(), cat=catalog(chair_quantity="p.table_width - 5000"))


def test_internal_component_operations_and_input_edges() -> None:
    from app.modules.production.domain.model import Component as C

    top = Product(
        "P",
        "P",
        ProductType.SELLABLE,
        components=(C("shell", "shell", None, "2"),),
        operations=(
            Operation(
                "S1",
                "Cut",
                OperationType.FABRICATION,
                D(2),
                component_id="shell",
                materials=(OperationMaterial("M", "3"),),
            ),
            Operation("S2", "Weld", OperationType.FABRICATION, D(2), component_id="shell"),
            Operation("PK", "Pack", OperationType.PACKAGING, D(1), component_input_ids=("shell",)),
            Operation("TR", "Ship", OperationType.TRANSPORTATION, D(1)),
        ),
    )
    cat = Catalog((top,), (Dependency("S1", "S2"), Dependency("PK", "TR")))
    graph = expand_product(cat, "P", {})
    assert set(graph.edges) == {("S1", "S2"), ("S2", "PK"), ("PK", "TR")}  # only S2 is terminal of the shell
    [row] = compute_requirements(graph, {}, {"M": MaterialInfo("M", "M", D(0), D(0), D(1))})
    assert row.required == D(6)
