"""Validator cases G1 to G12 (docs/phase1/02-bom-operations-dag.md) and related rules."""

from datetime import date
from decimal import Decimal

import pytest

from app.modules.production.domain.errors import DagValidationError, IssueCode, ValidationIssue
from app.modules.production.domain.expansion import expand_product, validate_expanded, validate_product
from app.modules.production.domain.graph import topological_order
from app.modules.production.domain.model import (
    Catalog,
    Component,
    Dependency,
    Operation,
    OperationMaterial,
    OperationType,
    Product,
    ProductType,
)
from app.modules.production.domain.planning import plan_quotation
from app.modules.production.domain.validation import raise_for_errors
from app.modules.production.domain.working_calendar import WorkingCalendar
from tests.production.placeholder import ROOT, catalog

D = Decimal
ONE = D(1)
FAB, ASM, PKG, TRN = (
    OperationType.FABRICATION,
    OperationType.ASSEMBLY,
    OperationType.PACKAGING,
    OperationType.TRANSPORTATION,
)


def op(op_id: str, kind: OperationType = FAB, days: Decimal | None = ONE, **kw: object) -> Operation:
    return Operation(op_id, f"op {op_id}", kind, days, **kw)  # type: ignore[arg-type]


def sellable(ops: list[Operation], deps: list[tuple[str, str]], **kw: object) -> Catalog:
    product = Product("P", "P", ProductType.SELLABLE, operations=tuple(ops), **kw)  # type: ignore[arg-type]
    return Catalog((product,), tuple(Dependency(a, b) for a, b in deps))


def codes(issues: tuple[ValidationIssue, ...], warnings: bool = False) -> list[str]:
    return [i.code.value for i in issues if i.is_warning is warnings]


def test_g1_valid_chain() -> None:
    cat = sellable([op("A", FAB), op("B", PKG), op("C", TRN)], [("A", "B"), ("B", "C")])
    assert validate_product(cat, "P", frozenset()) == ()
    graph = expand_product(cat, "P", {})
    assert [k for k in topological_order([n.key for n in graph.nodes], graph.edges)[0]] == ["A", "B", "C"]


def test_g2_valid_parallel() -> None:
    cat = sellable([op("A", PKG), op("B", FAB), op("C", TRN)], [("A", "C"), ("B", "C")])
    assert validate_product(cat, "P", frozenset()) == ()
    graph = expand_product(cat, "P", {})
    succ = {a: b for a, b in graph.edges}
    assert succ == {"A": "C", "B": "C"}  # A and B have no edge between them


def test_g3_self_edge() -> None:
    cat = sellable([op("A"), op("B", TRN)], [("A", "A")])
    issues = validate_product(cat, "P")
    assert codes(issues) == ["CYCLE"]
    assert issues[0].subjects == ("A",)


def test_g4_two_node_cycle_names_both_nodes() -> None:
    cat = sellable([op("A"), op("B")], [("A", "B"), ("B", "A")])
    issues = validate_product(cat, "P")
    assert codes(issues) == ["CYCLE"]
    assert issues[0].subjects == ("A", "B")
    assert "op A" in issues[0].message and "op B" in issues[0].message
    with pytest.raises(DagValidationError) as err:
        expand_product(cat, "P", {})
    assert err.value.code == "CYCLE"


def test_g5_long_cycle_names_all_nodes() -> None:
    cat = sellable([op("A"), op("B"), op("C")], [("A", "B"), ("B", "C"), ("C", "A")])
    [issue] = validate_product(cat, "P")
    assert issue.code is IssueCode.CYCLE
    assert issue.subjects == ("A", "B", "C")


def test_g6_orphan_edge_to_inactive_operation() -> None:
    cat = sellable([op("A"), op("B", is_active=False)], [("A", "B")])
    issues = validate_product(cat, "P")
    assert codes(issues) == ["ORPHAN_EDGE"]
    with pytest.raises(DagValidationError) as err:
        expand_product(cat, "P", {})
    assert err.value.code == "ORPHAN_EDGE"


def test_g6_orphan_edge_to_unknown_operation() -> None:
    cat = sellable([op("A")], [("A", "GHOST")])
    assert codes(validate_product(cat, "P")) == ["ORPHAN_EDGE"]


def test_g7_cross_product_edge() -> None:
    table = Product("TABLE", "TABLE", ProductType.COMPONENT, operations=(op("T1"),))
    chair = Product("CHAIR", "CHAIR", ProductType.COMPONENT, operations=(op("C1"),))
    top = Product(
        "P",
        "P",
        ProductType.SELLABLE,
        components=(Component("ct", "table", "TABLE"), Component("cc", "chair", "CHAIR")),
        operations=(op("F", TRN),),
    )
    cat = Catalog((top, table, chair), (Dependency("T1", "C1"),))
    assert codes(validate_product(cat, "P")) == ["CROSS_PRODUCT_EDGE"]


def test_g7_edge_to_a_product_outside_the_catalog_is_cross_product_not_orphan() -> None:
    top = Product("P", "P", ProductType.SELLABLE, operations=(op("F", TRN),))
    cat = Catalog((top,), (Dependency("F", "OTHER"),), foreign_operations={"OTHER": "ELSEWHERE"})
    assert codes(validate_product(cat, "P")) == ["CROSS_PRODUCT_EDGE"]


def test_g7_component_input_of_another_product() -> None:
    a = Product("A", "A", ProductType.COMPONENT, components=(Component("ca", "x", None),))
    top = Product(
        "P",
        "P",
        ProductType.SELLABLE,
        components=(Component("cp", "a", "A"),),
        operations=(op("F", TRN, component_input_ids=("ca",)),),
    )
    assert codes(validate_product(Catalog((top, a)), "P")) == ["CROSS_PRODUCT_EDGE"]


def test_g8_component_cycle() -> None:
    table = Product("TABLE", "TABLE", ProductType.COMPONENT, components=(Component("x", "chair", "CHAIR"),))
    chair = Product("CHAIR", "CHAIR", ProductType.COMPONENT, components=(Component("y", "table", "TABLE"),))
    top = Product(
        "P",
        "P",
        ProductType.SELLABLE,
        components=(Component("z", "table", "TABLE"),),
        operations=(op("F", TRN),),
    )
    issues = validate_product(Catalog((top, table, chair)), "P")
    assert codes(issues) == ["COMPONENT_CYCLE"]
    assert issues[0].subjects == ("TABLE", "CHAIR")
    with pytest.raises(DagValidationError) as err:
        expand_product(Catalog((top, table, chair)), "P", {})
    assert err.value.code == "COMPONENT_CYCLE"


def test_component_that_contains_itself_directly() -> None:
    loop = Product("L", "L", ProductType.COMPONENT, components=(Component("s", "self", "L"),))
    top = Product(
        "P", "P", ProductType.SELLABLE, components=(Component("z", "l", "L"),), operations=(op("F", TRN),)
    )
    assert codes(validate_product(Catalog((top, loop)), "P")) == ["COMPONENT_CYCLE"]


def test_g9_unknown_duration_is_a_warning_only() -> None:
    cat = sellable([op("A", PKG, None), op("B", TRN)], [("A", "B")])
    issues = validate_product(cat, "P", frozenset())
    assert codes(issues) == []
    assert codes(issues, warnings=True) == ["UNKNOWN_DURATION"]
    assert len(raise_for_errors(issues)) == 1  # warnings do not raise


def test_g10_bad_formula_unknown_parameter() -> None:
    material = OperationMaterial("M", "p.missing * 2")
    cat = sellable([op("A", PKG, materials=(material,)), op("B", TRN)], [("A", "B")])
    issues = validate_product(cat, "P", frozenset({"width"}))
    assert codes(issues) == ["BAD_FORMULA"]
    assert issues[0].subjects == ("A", "M")
    assert validate_product(cat, "P", None) == ()  # without parameter names only syntax is checked


@pytest.mark.parametrize("formula", ["1 +", "p.a ** 2", "__import__(1)", ""])
def test_g10_bad_formula_syntax_in_each_formula_slot(formula: str) -> None:
    for cat in (
        sellable([op("A", PKG, materials=(OperationMaterial("M", formula),)), op("B", TRN)], [("A", "B")]),
        sellable([op("A", PKG, condition_expr=formula), op("B", TRN)], [("A", "B")]),
        sellable(
            [op("A", PKG), op("B", TRN)],
            [("A", "B")],
            components=(Component("c", "c", None, quantity_formula=formula),),
        ),
    ):
        assert "BAD_FORMULA" in codes(validate_product(cat, "P", frozenset({"a"})))


def test_g11_skipped_operation_reconnects_edges_and_stays_acyclic() -> None:
    cat = sellable(
        [op("A", FAB), op("B", ASM, condition_expr="p.optional"), op("C", PKG), op("D", TRN)],
        [("A", "B"), ("B", "C"), ("C", "D")],
    )
    skipped = expand_product(cat, "P", {"optional": False})
    assert [n.key for n in skipped.nodes] == ["A", "C", "D"]
    assert skipped.edges == (("A", "C"), ("C", "D"))
    assert skipped.skipped_keys == ("B",)
    assert validate_expanded(skipped) == []
    kept = expand_product(cat, "P", {"optional": True})
    assert kept.edges == (("A", "B"), ("B", "C"), ("C", "D"))


def test_skipping_several_in_a_row_reconnects_through_the_chain() -> None:
    cat = sellable(
        [
            op("A", FAB),
            op("B", FAB, condition_expr="p.x"),
            op("C", FAB, condition_expr="p.x"),
            op("D", PKG),
            op("E", TRN),
        ],
        [("A", "B"), ("B", "C"), ("C", "D"), ("D", "E")],
    )
    graph = expand_product(cat, "P", {"x": False})
    assert graph.edges == (("A", "D"), ("D", "E"))


def test_skipped_node_joins_all_predecessors_to_all_successors() -> None:
    cat = sellable(
        [
            op("A", FAB),
            op("B", FAB),
            op("S", ASM, condition_expr="p.x"),
            op("C", PKG),
            op("D", PKG),
            op("E", TRN),
        ],
        [("A", "S"), ("B", "S"), ("S", "C"), ("S", "D"), ("C", "E"), ("D", "E")],
    )
    graph = expand_product(cat, "P", {"x": False})
    assert set(graph.edges) == {("A", "C"), ("A", "D"), ("B", "C"), ("B", "D"), ("C", "E"), ("D", "E")}


def test_g12_no_terminal_when_everything_is_skipped() -> None:
    cat = sellable(
        [op("A", PKG, condition_expr="p.never"), op("B", TRN, condition_expr="p.never")], [("A", "B")]
    )
    graph = expand_product(cat, "P", {"never": False})
    assert graph.nodes == ()
    assert codes(tuple(validate_expanded(graph))) == ["NO_TERMINAL"]
    with pytest.raises(DagValidationError) as err:
        plan_quotation(cat, "P", {"never": False}, {}, WorkingCalendar(), date(2026, 1, 5))
    assert err.value.code == "NO_TERMINAL"


@pytest.mark.parametrize(
    "ops",
    [
        [op("A", FAB), op("B", TRN)],  # transport without packaging before it
        [op("A", PKG), op("B", FAB)],  # terminal is not transportation
        [op("A", PKG), op("B", TRN), op("C", FAB)],  # an extra terminal
        [op("A", PKG), op("B", TRN), op("C", TRN)],  # two transportation terminals
    ],
)
def test_v5_bad_terminal(ops: list[Operation]) -> None:
    deps = [("A", "B")]
    assert codes(validate_product(sellable(ops, deps), "P")) == ["BAD_TERMINAL"]


def test_v5_applies_only_to_sellable_products() -> None:
    comp = Product("C", "C", ProductType.COMPONENT, operations=(op("A", FAB),))
    assert validate_product(Catalog((comp,)), "C") == ()


def test_placeholder_product_is_valid() -> None:
    issues = validate_product(catalog(), ROOT, frozenset({"table_width"}))
    assert codes(issues) == []
    # F3 takes its duration from the transport rate, so no unknown-duration warning for it.
    assert codes(issues, warnings=True) == []
    assert validate_product(catalog(), ROOT, frozenset()) != ()  # p.table_width is not a known name
