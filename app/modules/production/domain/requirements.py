"""Material aggregation and generated procurement nodes.

``compute_requirements`` follows the algorithm in docs/phase2/01-requirements-and-pricing.md:

* ``required(m)`` is the sum over active operations of ``formula x multiplicity``. The
  multiplicity is applied once, here. Aggregation is at quotation level, so two operations that
  use one material share its stock.
* ``available = max(0, on_hand - reserved)`` (informational, nothing is reserved).
* ``planned = min(required, available)`` and ``missing = max(0, required - available)``.

``build_schedule_graph`` adds one generated ``PROCUREMENT`` node per material with
``missing > 0`` (D-04), with the material's lead time as duration (``None`` stays unknown), and an
edge from it to every operation that consumes the material.

Decisions where the document is silent:

* An operation "consumes" a material when its quantity (formula x multiplicity) is above zero.
  A zero quantity creates no procurement edge.
* Rows are returned sorted by material code, then id. Materials whose required quantity is 0
  still get a row (all zeros).
* A material that is missing from the input, or inactive, raises ``PlanningDataError``
  (``MATERIAL_NOT_FOUND`` or ``MATERIAL_INACTIVE``). The quotation then fails with a safe reason.
* Procurement node key: ``procurement:<material id>``. Its name is ``Procurement <material code>``.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from decimal import Decimal

from app.modules.production.domain.errors import PlanningDataError
from app.modules.production.domain.formula import parse_quantity
from app.modules.production.domain.model import (
    ExpandedGraph,
    MaterialInfo,
    MaterialRequirement,
    OperationType,
    ScheduleGraph,
    ScheduleNode,
)

_ZERO = Decimal(0)

PROCUREMENT_KEY_PREFIX = "procurement:"


def compute_requirements(
    graph: ExpandedGraph,
    params: Mapping[str, Decimal | bool],
    materials: Mapping[str, MaterialInfo],
) -> tuple[MaterialRequirement, ...]:
    demand: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    consumers: dict[str, list[str]] = defaultdict(list)
    for node in graph.nodes:
        for item in node.materials:
            per_unit = parse_quantity(item.quantity_formula).evaluate_quantity(params)
            quantity = per_unit * node.multiplicity  # multiplicity applied once, here
            demand[item.material_id] += quantity
            if quantity > _ZERO and node.key not in consumers[item.material_id]:
                consumers[item.material_id].append(node.key)

    rows: list[MaterialRequirement] = []
    for material_id, required in demand.items():
        info = materials.get(material_id)
        if info is None:
            raise PlanningDataError("MATERIAL_NOT_FOUND", "a required material does not exist")
        if not info.is_active:
            raise PlanningDataError("MATERIAL_INACTIVE", f"material {info.code} is inactive")
        available = max(_ZERO, info.on_hand_quantity - info.reserved_quantity)
        rows.append(
            MaterialRequirement(
                material_id=material_id,
                material_code=info.code,
                required=required,
                available=available,
                planned=min(required, available),
                missing=max(_ZERO, required - available),
                procurement_lead_time_days=info.procurement_lead_time_days,
                consumer_keys=tuple(sorted(consumers[material_id])),
            )
        )
    rows.sort(key=lambda r: (r.material_code, r.material_id))
    return tuple(rows)


def procurement_key(material_id: str) -> str:
    return f"{PROCUREMENT_KEY_PREFIX}{material_id}"


def build_schedule_graph(
    graph: ExpandedGraph, requirements: tuple[MaterialRequirement, ...]
) -> ScheduleGraph:
    nodes = [ScheduleNode(n.key, n.name, n.operation_type, n.duration_days) for n in graph.nodes]
    edges = list(graph.edges)
    for row in requirements:
        if row.missing <= _ZERO:
            continue
        key = procurement_key(row.material_id)
        nodes.append(
            ScheduleNode(
                key,
                f"Procurement {row.material_code}",
                OperationType.PROCUREMENT,
                row.procurement_lead_time_days,
            )
        )
        edges.extend((key, consumer) for consumer in row.consumer_keys)
    return ScheduleGraph(tuple(sorted(nodes, key=lambda n: n.key)), tuple(sorted(edges)))
