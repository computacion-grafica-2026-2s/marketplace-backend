"""Plain input and output structures of the planning engine.

All structures are frozen dataclasses. Identifiers are plain strings (the repository adapter
converts database UUIDs with ``str()``), and every quantity and duration is a ``Decimal`` or
``None`` (``None`` means unknown, never zero). There is no ``float`` in this package.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from functools import cached_property


class OperationType(StrEnum):
    FABRICATION = "FABRICATION"
    ASSEMBLY = "ASSEMBLY"
    PACKAGING = "PACKAGING"
    TRANSPORTATION = "TRANSPORTATION"
    PROCUREMENT = "PROCUREMENT"  # generated per quotation, never stored (D-03)


# Order of the five stages in breakdowns (source plan, email and API).
STAGE_ORDER: tuple[OperationType, ...] = (
    OperationType.PROCUREMENT,
    OperationType.FABRICATION,
    OperationType.ASSEMBLY,
    OperationType.PACKAGING,
    OperationType.TRANSPORTATION,
)


class DurationSource(StrEnum):
    FIXED = "FIXED"
    TRANSPORT_RATE = "TRANSPORT_RATE"


class ProductType(StrEnum):
    SELLABLE = "SELLABLE"
    COMPONENT = "COMPONENT"


class EstimateStatus(StrEnum):
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"


# ---------------------------------------------------------------------------------------------
# Stored data (input)
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class OperationMaterial:
    """A material consumed by an operation. The formula describes one unit of the owning component."""

    material_id: str
    quantity_formula: str


@dataclass(frozen=True)
class Operation:
    """A stored production operation (table ``production_operations`` plus its child rows).

    ``component_id`` is set only for operations of an internal component (the id of the
    ``Component`` row with ``component_product_id is None``). ``component_input_ids`` lists the
    components that must be finished before this operation (``operation_component_inputs``).
    ``duration_days`` is ``None`` when unknown.
    """

    id: str
    name: str
    operation_type: OperationType
    duration_days: Decimal | None
    duration_source: DurationSource = DurationSource.FIXED
    condition_expr: str | None = None
    is_active: bool = True
    component_id: str | None = None
    materials: tuple[OperationMaterial, ...] = ()
    component_input_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class Component:
    """A row of ``product_components``. ``component_product_id is None`` means internal component."""

    id: str
    name: str
    component_product_id: str | None
    quantity_formula: str = "1"
    is_active: bool = True


@dataclass(frozen=True)
class Product:
    id: str
    code: str
    product_type: ProductType
    components: tuple[Component, ...] = ()
    operations: tuple[Operation, ...] = ()


@dataclass(frozen=True)
class Dependency:
    """A stored ``operation_dependencies`` row: ``predecessor`` must finish before ``successor``."""

    predecessor_id: str
    successor_id: str


@dataclass(frozen=True)
class Catalog:
    """Everything the engine needs about the products reachable from the product being quoted.

    ``foreign_operations`` maps the id of an operation that belongs to a product outside this
    catalog to that product's id. It exists only so that rule V4 can recognize a dependency that
    leaves the product (such an edge is a ``CROSS_PRODUCT_EDGE`` and not an orphan).
    """

    products: tuple[Product, ...]
    dependencies: tuple[Dependency, ...] = ()
    foreign_operations: Mapping[str, str] = field(default_factory=dict)

    @cached_property
    def products_by_id(self) -> Mapping[str, Product]:
        return {p.id: p for p in self.products}

    @cached_property
    def operations_by_id(self) -> Mapping[str, Operation]:
        return {op.id: op for p in self.products for op in p.operations}

    @cached_property
    def operation_owner(self) -> Mapping[str, str]:
        """Operation id to the id of the product that owns it (own and foreign operations)."""
        owners = {op.id: p.id for p in self.products for op in p.operations}
        owners.update({k: v for k, v in self.foreign_operations.items() if k not in owners})
        return owners

    @cached_property
    def components_by_id(self) -> Mapping[str, tuple[str, Component]]:
        """Component row id to ``(parent product id, component)``."""
        return {c.id: (p.id, c) for p in self.products for c in p.components}


@dataclass(frozen=True)
class MaterialInfo:
    """Stock and lead time of one material at calculation time."""

    id: str
    code: str
    on_hand_quantity: Decimal
    reserved_quantity: Decimal
    procurement_lead_time_days: Decimal | None
    is_active: bool = True


# ---------------------------------------------------------------------------------------------
# Expanded graph (output of expand_product)
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ExpandedOperation:
    """One operation instance of the expanded graph.

    ``key`` is unique and stable: the ids of the component rows that lead to the instance,
    then the operation id, joined by ``/`` (``"<component id>/<operation id>"``; operations of
    the product itself have just their operation id). ``multiplicity`` is the product of the
    multiplicities of the components on the path. It applies to material demand only.
    """

    key: str
    operation_id: str
    name: str
    operation_type: OperationType
    duration_days: Decimal | None
    multiplicity: Decimal
    product_id: str
    component_path: tuple[str, ...]
    materials: tuple[OperationMaterial, ...]


@dataclass(frozen=True)
class ExpandedGraph:
    """Active operations and edges for one configuration, sorted by key."""

    root_product_id: str
    nodes: tuple[ExpandedOperation, ...]
    edges: tuple[tuple[str, str], ...]
    skipped_keys: tuple[str, ...] = ()

    @cached_property
    def nodes_by_key(self) -> Mapping[str, ExpandedOperation]:
        return {n.key: n for n in self.nodes}


# ---------------------------------------------------------------------------------------------
# Requirements (output of compute_requirements)
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class MaterialRequirement:
    """One row for ``quotation_materials``. ``available = max(0, on_hand - reserved)``."""

    material_id: str
    material_code: str
    required: Decimal
    available: Decimal
    planned: Decimal
    missing: Decimal
    procurement_lead_time_days: Decimal | None
    consumer_keys: tuple[str, ...]  # keys of the operations that consume it (quantity > 0)


# ---------------------------------------------------------------------------------------------
# Scheduling (input and output of schedule)
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ScheduleNode:
    key: str
    name: str
    node_type: OperationType
    duration_days: Decimal | None  # None = unknown


@dataclass(frozen=True)
class ScheduleGraph:
    nodes: tuple[ScheduleNode, ...]
    edges: tuple[tuple[str, str], ...]  # (predecessor key, successor key)


@dataclass(frozen=True)
class ScheduledNode:
    """Result for one node.

    ``duration_days`` is the duration used (the fallback when ``used_fallback``), ``None`` when
    unknown. ``es`` and ``ef`` are ``None`` when they cannot be known: ``ef`` is ``None`` for an
    unknown node and ``es`` and ``ef`` are ``None`` for everything downstream of one.
    """

    key: str
    name: str
    node_type: OperationType
    duration_days: Decimal | None
    used_fallback: bool
    es: Decimal | None
    ef: Decimal | None
    on_critical_path: bool  # on the chosen critical path


@dataclass(frozen=True)
class StageWindow:
    """Informational: earliest start and latest finish over all nodes of one stage."""

    first_start: Decimal
    last_finish: Decimal


@dataclass(frozen=True)
class ScheduleResult:
    """Outcome of the CPM scheduler.

    When ``estimate_status`` is ``UNAVAILABLE`` the fields ``total_days``, ``critical_path``,
    ``critical_paths`` and ``stage_breakdown`` are empty or ``None``. ``known_lower_bound_days``
    is then the total with unknown durations counted as 0. It is **a lower bound only, not an
    estimate**, and must never be shown as the delivery time.
    """

    estimate_status: EstimateStatus
    nodes: tuple[ScheduledNode, ...]  # topological order
    total_days: Decimal | None
    known_lower_bound_days: Decimal
    critical_path: tuple[str, ...]  # chosen path, node keys from first to last
    critical_paths: tuple[tuple[str, ...], ...]  # all tied paths (capped), chosen one first
    critical_paths_truncated: bool
    stage_breakdown: Mapping[OperationType, Decimal] | None
    stage_windows: Mapping[OperationType, StageWindow]
    unknown_node_keys: tuple[str, ...]
    fallback_node_keys: tuple[str, ...]

    @property
    def node_by_key(self) -> Mapping[str, ScheduledNode]:
        return {n.key: n for n in self.nodes}
