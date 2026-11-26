"""``expand_product``: turn stored product data plus one configuration into an expanded graph.

Steps (docs/phase2/01-requirements-and-pricing.md, "expand_product"):

1. Collect the active operations of the product. An operation whose ``condition_expr`` evaluates
   to false is removed and its edges are reconnected (every predecessor is joined to every
   successor).
2. For every active component row, evaluate ``quantity_formula`` to get the multiplicity.
   Catalog components (``component_product_id`` set) are expanded recursively with the product
   of the multiplicities on the path. Operations of an internal component use that component's
   multiplicity.
3. The multiplicity is stored on each node and used for material demand only. It never changes a
   duration (D-02).
4. Edges: stored dependencies, plus a component input edge from every terminal operation of a
   component to each operation that lists that component in ``component_input_ids``.

Decisions where the document is silent:

* Node key: the ids of the component rows on the path, then the operation id, joined by ``/``.
  The same catalog component used twice therefore gives two distinct instances.
* A component whose multiplicity evaluates to 0 is treated like a skipped operation: its
  operations are removed and their edges reconnected.
* The terminal operations of a component are its operations (of the component product with no
  ``component_id``, or of the internal component) that have no outgoing dependency to another
  operation of the same component instance. Terminals are computed before removal, so a skipped
  terminal is bridged by the reconnection rule.
* Inactive components are ignored, and so are the operations of an inactive internal component.
* ``expand_product`` checks structure (V1, V3, V4, V7, formula syntax) and cycles (V2) and raises
  ``DagValidationError``. The terminal rule (V5) is a separate check, ``validate_expanded``, so
  that a graph that became empty after skips can be reported on its own.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from decimal import Decimal

from app.modules.production.domain.errors import DagValidationError, ValidationIssue
from app.modules.production.domain.formula import parse_condition, parse_quantity
from app.modules.production.domain.graph import find_cycle
from app.modules.production.domain.model import (
    Catalog,
    DurationSource,
    ExpandedGraph,
    ExpandedOperation,
    ProductType,
)
from app.modules.production.domain.validation import (
    check_graph,
    check_structure,
    check_terminals,
    raise_for_errors,
)

_ONE = Decimal(1)


class _Builder:
    def __init__(
        self,
        catalog: Catalog,
        params: Mapping[str, Decimal | bool] | None,
        transport_duration_days: Decimal | None,
    ) -> None:
        self.catalog = catalog
        self.params = params
        self.transport = transport_duration_days
        self.nodes: dict[str, ExpandedOperation] = {}
        self.edges: set[tuple[str, str]] = set()
        self.removed: set[str] = set()

    def instantiate(self, product_id: str, path: tuple[str, ...], mult: Decimal, removed: bool) -> list[str]:
        """Add one instance of a product. Return its terminal operation keys."""
        product = self.catalog.products_by_id[product_id]
        comps = {c.id: c for c in product.components if c.is_active}
        comp_mult: dict[str, Decimal] = {}
        comp_terminals: dict[str, list[str]] = {}
        for comp in comps.values():
            quantity = _ONE
            if self.params is not None:
                quantity = parse_quantity(comp.quantity_formula).evaluate_quantity(self.params)
            comp_mult[comp.id] = mult * quantity
            if comp.component_product_id is not None:
                comp_terminals[comp.id] = self.instantiate(
                    comp.component_product_id,
                    (*path, comp.id),
                    comp_mult[comp.id],
                    removed or comp_mult[comp.id] == 0,
                )

        keys: dict[str, str] = {}  # operation id -> node key, for this instance
        owner_comp: dict[str, str | None] = {}
        for op in product.operations:
            if not op.is_active or (op.component_id is not None and op.component_id not in comps):
                continue
            key = "/".join((*path, op.id))
            op_mult = comp_mult[op.component_id] if op.component_id is not None else mult
            is_removed = removed or op_mult == 0
            if not is_removed and self.params is not None and op.condition_expr is not None:
                is_removed = not parse_condition(op.condition_expr).evaluate_condition(self.params)
            duration = (
                self.transport if op.duration_source is DurationSource.TRANSPORT_RATE else op.duration_days
            )
            self.nodes[key] = ExpandedOperation(
                key=key,
                operation_id=op.id,
                name=op.name,
                operation_type=op.operation_type,
                duration_days=duration,
                multiplicity=op_mult,
                product_id=product.id,
                component_path=path,
                materials=op.materials,
            )
            if is_removed:
                self.removed.add(key)
            keys[op.id] = key
            owner_comp[op.id] = op.component_id

        has_successor_in_group: set[str] = set()
        for dep in self.catalog.dependencies:
            a, b = dep.predecessor_id, dep.successor_id
            if a in keys and b in keys:
                self.edges.add((keys[a], keys[b]))
                if owner_comp[a] == owner_comp[b]:
                    has_successor_in_group.add(a)

        for comp in comps.values():
            if comp.component_product_id is None:
                comp_terminals[comp.id] = [
                    keys[op_id]
                    for op_id, owner in owner_comp.items()
                    if owner == comp.id and op_id not in has_successor_in_group
                ]
        for op in product.operations:
            if op.id in keys:
                for comp_id in op.component_input_ids:
                    for terminal in comp_terminals.get(comp_id, ()):
                        self.edges.add((terminal, keys[op.id]))

        return [
            keys[op_id]
            for op_id, owner in owner_comp.items()
            if owner is None and op_id not in has_successor_in_group
        ]


def _build(
    catalog: Catalog,
    root_id: str,
    params: Mapping[str, Decimal | bool] | None,
    transport_duration_days: Decimal | None,
) -> ExpandedGraph:
    builder = _Builder(catalog, params, transport_duration_days)
    builder.instantiate(root_id, (), _ONE, False)

    cycle = find_cycle(builder.nodes, builder.edges)
    if cycle is not None:
        labels = {key: node.name for key, node in builder.nodes.items()}
        raise DagValidationError(tuple(check_graph(builder.nodes, builder.edges, labels)))

    succ: dict[str, set[str]] = defaultdict(set)
    pred: dict[str, set[str]] = defaultdict(set)
    for a, b in builder.edges:
        succ[a].add(b)
        pred[b].add(a)
    for key in sorted(builder.removed):  # reconnect: predecessors joined to successors
        for p in pred[key]:
            succ[p].discard(key)
        for s in succ[key]:
            pred[s].discard(key)
        for p in pred[key]:
            for s in succ[key]:
                succ[p].add(s)
                pred[s].add(p)
        pred.pop(key, None)
        succ.pop(key, None)

    nodes = tuple(builder.nodes[k] for k in sorted(builder.nodes) if k not in builder.removed)
    edges = tuple(sorted((a, b) for a, targets in succ.items() for b in targets))
    return ExpandedGraph(root_id, nodes, edges, tuple(sorted(builder.removed)))


def expand_product(
    catalog: Catalog,
    root_id: str,
    params: Mapping[str, Decimal | bool],
    transport_duration_days: Decimal | None = None,
) -> ExpandedGraph:
    """Expand ``root_id`` for the configuration ``params`` (see the module docstring).

    ``transport_duration_days`` is the duration of ``TRANSPORT_RATE`` operations from the
    ``transport_rates`` row of the destination (``None`` when there is no row or it is unknown).
    Raises ``DagValidationError`` on a structural error or a cycle and ``FormulaError`` when a
    formula fails to evaluate.
    """
    issues = check_structure(catalog, root_id, None)
    raise_for_errors(issues)
    return _build(catalog, root_id, params, transport_duration_days)


def validate_expanded(graph: ExpandedGraph) -> list[ValidationIssue]:
    """V1, V2, V3 and V5 on an expanded graph."""
    issues = check_graph([n.key for n in graph.nodes], graph.edges, {n.key: n.name for n in graph.nodes})
    if not any(i.code.value == "CYCLE" for i in issues):
        issues.extend(check_terminals(graph))
    return issues


def validate_product(
    catalog: Catalog, root_id: str, parameter_names: frozenset[str] | None = None
) -> tuple[ValidationIssue, ...]:
    """Run V1 to V8 on the stored data of ``root_id`` (what an admin save and the seed check run).

    Conditions are not evaluated (every operation counts as active and every multiplicity as 1),
    so the result describes the structure that any configuration can only shrink. Returns all
    findings, warnings included. Use ``raise_for_errors`` to turn errors into an exception.
    """
    issues = check_structure(catalog, root_id, parameter_names)
    if any(not i.is_warning for i in issues):
        return tuple(issues)
    try:
        graph = _build(catalog, root_id, None, None)
    except DagValidationError as exc:
        return (*issues, *exc.issues)
    if catalog.products_by_id[root_id].product_type is ProductType.SELLABLE:
        issues.extend(validate_expanded(graph))
    else:
        issues.extend(check_graph([n.key for n in graph.nodes], graph.edges))
    return tuple(issues)
