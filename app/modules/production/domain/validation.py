"""DAG validation rules V1 to V8 (docs/phase1/02-bom-operations-dag.md).

Two layers:

* ``check_structure`` looks at the stored data of the products reachable from one root product:
  V1 (self edge), V3 (orphan edge), V4 (cross-product edge), V6 (unknown duration, warning),
  V7 (component cycle) and V8 (formulas).
* ``check_graph`` and ``check_terminals`` look at an expanded graph: V1 and V2 (cycle), V3
  (an edge end that is not a node) and V5 (terminal operations).

Findings are returned as ``ValidationIssue`` lists. ``raise_for_errors`` turns the errors
(not the warnings) into a ``DagValidationError``.

Decisions where the document is silent:

* V5 on an expanded graph: no nodes at all is ``NO_TERMINAL``. Otherwise the terminal nodes
  (no successor) must be exactly one ``TRANSPORTATION`` node that has a ``PACKAGING`` node among its
  ancestors. Any other shape is ``BAD_TERMINAL``.
* A dependency touching an inactive operation, an unknown operation, an inactive component or a
  component of another product is reported with the code the document gives for that situation
  (``ORPHAN_EDGE`` or ``CROSS_PRODUCT_EDGE``). A component that points to a product missing from
  the catalog is an ``ORPHAN_EDGE``.
* V8 checks every formula of the reachable, active components and operations. If
  ``parameter_names`` is ``None`` only syntax is checked.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from app.modules.production.domain.errors import (
    DagValidationError,
    IssueCode,
    PlanningDataError,
    ValidationIssue,
)
from app.modules.production.domain.formula import check_formula
from app.modules.production.domain.graph import adjacency, ancestors, find_cycle
from app.modules.production.domain.model import (
    Catalog,
    DurationSource,
    ExpandedGraph,
    Operation,
    OperationType,
    Product,
)


def raise_for_errors(issues: Iterable[ValidationIssue]) -> tuple[ValidationIssue, ...]:
    """Raise ``DagValidationError`` if any issue is an error. Return the warnings otherwise."""
    all_issues = tuple(issues)
    if any(not i.is_warning for i in all_issues):
        raise DagValidationError(all_issues)
    return all_issues


def reachable_products(catalog: Catalog, root_id: str) -> list[Product]:
    """The root product and every product reachable through active components (DFS, no repeats)."""
    root = catalog.products_by_id.get(root_id)
    if root is None:
        raise PlanningDataError("PRODUCT_NOT_FOUND", "the product is not part of the catalog")
    seen: set[str] = set()
    order: list[Product] = []
    stack = [root]
    while stack:
        product = stack.pop()
        if product.id in seen:
            continue
        seen.add(product.id)
        order.append(product)
        for comp in reversed(product.components):
            if comp.is_active and comp.component_product_id is not None:
                child = catalog.products_by_id.get(comp.component_product_id)
                if child is not None:
                    stack.append(child)
    return order


def check_graph(
    keys: Iterable[str],
    edges: Iterable[tuple[str, str]],
    labels: Mapping[str, str] | None = None,
) -> list[ValidationIssue]:
    """V1, V2, V3 on a generic graph. ``labels`` maps keys to the names shown in messages."""
    key_list = list(keys)
    key_set = set(key_list)
    edge_list = list(edges)
    names = labels or {}

    def label(key: str) -> str:
        return names.get(key, key)

    issues: list[ValidationIssue] = []
    for a, b in sorted(set(edge_list)):
        if a not in key_set or b not in key_set:
            missing = a if a not in key_set else b
            issues.append(
                ValidationIssue(
                    IssueCode.ORPHAN_EDGE,
                    f"edge {label(a)} -> {label(b)} uses {label(missing)}, which is not an active operation",
                    (a, b),
                )
            )
    valid_edges = [(a, b) for a, b in edge_list if a in key_set and b in key_set]
    cycle = find_cycle(key_list, valid_edges)
    if cycle is not None:
        code_names = " -> ".join([*(label(k) for k in cycle), label(cycle[0])])
        issues.append(ValidationIssue(IssueCode.CYCLE, f"dependency cycle: {code_names}", cycle))
    return issues


def check_terminals(graph: ExpandedGraph) -> list[ValidationIssue]:
    """V5 on an expanded graph (see module docstring for the exact rule)."""
    if not graph.nodes:
        return [ValidationIssue(IssueCode.NO_TERMINAL, "the product has no active operation")]
    keys = [n.key for n in graph.nodes]
    succ, pred = adjacency(keys, graph.edges)
    terminals = [k for k in keys if not succ[k]]
    if not terminals:  # only possible with a cycle, which check_graph reports
        return [ValidationIssue(IssueCode.NO_TERMINAL, "the graph has no terminal operation")]
    by_key = graph.nodes_by_key
    transport = [k for k in terminals if by_key[k].operation_type is OperationType.TRANSPORTATION]
    if len(transport) != 1 or len(terminals) != 1:
        return [
            ValidationIssue(
                IssueCode.BAD_TERMINAL,
                "the terminal operations must be exactly one TRANSPORTATION operation",
                tuple(sorted(terminals)),
            )
        ]
    upstream = ancestors(transport[0], pred)
    if not any(by_key[k].operation_type is OperationType.PACKAGING for k in upstream):
        return [
            ValidationIssue(
                IssueCode.BAD_TERMINAL,
                "the TRANSPORTATION operation must come after a PACKAGING operation",
                (transport[0],),
            )
        ]
    return []


def _component_cycle(catalog: Catalog, root_id: str) -> tuple[str, ...] | None:
    """A cycle in the component graph reachable from ``root_id``, as product codes, or ``None``."""
    state: dict[str, int] = {}  # 1 = on the stack, 2 = done
    stack: list[str] = []

    def visit(product_id: str) -> tuple[str, ...] | None:
        product = catalog.products_by_id.get(product_id)
        if product is None:
            return None
        state[product_id] = 1
        stack.append(product_id)
        for comp in product.components:
            child = comp.component_product_id
            if not comp.is_active or child is None:
                continue
            if state.get(child) == 1:
                ids = stack[stack.index(child) :]
                return tuple(catalog.products_by_id[i].code for i in ids)
            if child not in state:
                found = visit(child)
                if found is not None:
                    return found
        stack.pop()
        state[product_id] = 2
        return None

    return visit(root_id)


def check_structure(
    catalog: Catalog, root_id: str, parameter_names: frozenset[str] | None = None
) -> list[ValidationIssue]:
    """V1, V3, V4, V6, V7, V8 on stored data reachable from ``root_id``."""
    issues: list[ValidationIssue] = []
    products = reachable_products(catalog, root_id)
    product_ids = {p.id for p in products}

    cycle = _component_cycle(catalog, root_id)
    if cycle is not None:
        names = " -> ".join([*cycle, cycle[0]])
        issues.append(ValidationIssue(IssueCode.COMPONENT_CYCLE, f"component cycle: {names}", cycle))

    ops = catalog.operations_by_id
    owner = catalog.operation_owner
    for dep in catalog.dependencies:
        a, b = dep.predecessor_id, dep.successor_id
        if owner.get(a) not in product_ids and owner.get(b) not in product_ids:
            continue  # not part of this quotation
        if a == b:
            issues.append(ValidationIssue(IssueCode.CYCLE, f"operation {a} depends on itself", (a,)))
            continue
        missing = [x for x in (a, b) if x not in owner or (x in ops and not ops[x].is_active)]
        if missing:
            issues.append(
                ValidationIssue(
                    IssueCode.ORPHAN_EDGE,
                    f"dependency {a} -> {b} uses an unknown or inactive operation",
                    (a, b),
                )
            )
        elif owner[a] != owner[b]:
            issues.append(
                ValidationIssue(
                    IssueCode.CROSS_PRODUCT_EDGE,
                    f"dependency {a} -> {b} joins operations of different products",
                    (a, b),
                )
            )

    for product in products:
        for comp in product.components:
            child = comp.component_product_id
            if comp.is_active and child is not None and child not in catalog.products_by_id:
                issues.append(
                    ValidationIssue(
                        IssueCode.ORPHAN_EDGE,
                        f"component {comp.name} refers to a product that does not exist",
                        (comp.id,),
                    )
                )
        for op in product.operations:
            if not op.is_active:
                continue
            for comp_id in op.component_input_ids:
                found = catalog.components_by_id.get(comp_id)
                if found is None or not found[1].is_active:
                    issues.append(
                        ValidationIssue(
                            IssueCode.ORPHAN_EDGE,
                            f"operation {op.name} requires a component that is unknown or inactive",
                            (op.id, comp_id),
                        )
                    )
                elif found[0] != product.id:
                    issues.append(
                        ValidationIssue(
                            IssueCode.CROSS_PRODUCT_EDGE,
                            f"operation {op.name} requires a component of another product",
                            (op.id, comp_id),
                        )
                    )
            if op.duration_source is DurationSource.FIXED and op.duration_days is None:
                issues.append(
                    ValidationIssue(
                        IssueCode.UNKNOWN_DURATION,
                        f"operation {op.name} has an unknown duration, so the estimate is unavailable",
                        (op.id,),
                        is_warning=True,
                    )
                )
            issues.extend(_formula_issues(op, parameter_names))
        for comp in product.components:
            if comp.is_active:
                err = _check(comp.quantity_formula, False, parameter_names)
                if err is not None:
                    issues.append(
                        ValidationIssue(
                            IssueCode.BAD_FORMULA,
                            f"quantity formula of component {comp.name}: {err}",
                            (comp.id,),
                        )
                    )
    return issues


def _check(source: str, is_condition: bool, names: frozenset[str] | None) -> str | None:
    err = check_formula(source, is_condition=is_condition, known_parameters=names)
    return None if err is None else err.message


def _formula_issues(op: Operation, names: frozenset[str] | None) -> list[ValidationIssue]:
    op_id, op_name = op.id, op.name
    issues: list[ValidationIssue] = []
    if op.condition_expr is not None:
        err = _check(op.condition_expr, True, names)
        if err is not None:
            issues.append(
                ValidationIssue(IssueCode.BAD_FORMULA, f"condition of operation {op_name}: {err}", (op_id,))
            )
    for material in op.materials:
        err = _check(material.quantity_formula, False, names)
        if err is not None:
            issues.append(
                ValidationIssue(
                    IssueCode.BAD_FORMULA,
                    f"material formula of operation {op_name}: {err}",
                    (op_id, material.material_id),
                )
            )
    return issues
