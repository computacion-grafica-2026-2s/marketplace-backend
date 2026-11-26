"""``plan_quotation``: the whole planning pipeline for one quotation, as pure functions.

expand the product, validate the expanded graph (V1 to V5), aggregate material requirements,
add procurement nodes, run the CPM scheduler and compute the delivery date. Persistence,
pricing and the quotation status transitions (``FAILED``, ``REQUIRES_REVIEW``) belong to the
caller (task B5): the caller maps ``DagValidationError``, ``FormulaError`` and
``PlanningDataError`` to ``FAILED`` and an ``UNAVAILABLE`` estimate to ``REQUIRES_REVIEW``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from app.modules.production.domain.errors import ValidationIssue
from app.modules.production.domain.expansion import expand_product, validate_expanded
from app.modules.production.domain.model import (
    Catalog,
    EstimateStatus,
    ExpandedGraph,
    MaterialInfo,
    MaterialRequirement,
    OperationType,
    ScheduleGraph,
    ScheduleResult,
)
from app.modules.production.domain.requirements import build_schedule_graph, compute_requirements
from app.modules.production.domain.scheduling import schedule
from app.modules.production.domain.validation import check_structure, raise_for_errors
from app.modules.production.domain.working_calendar import WorkingCalendar


@dataclass(frozen=True)
class PlanningResult:
    graph: ExpandedGraph
    requirements: tuple[MaterialRequirement, ...]
    schedule_graph: ScheduleGraph
    schedule: ScheduleResult
    warnings: tuple[ValidationIssue, ...]
    calendar: WorkingCalendar
    start_date: date
    delivery_date: date | None  # None when the estimate is UNAVAILABLE

    @property
    def estimate_status(self) -> EstimateStatus:
        return self.schedule.estimate_status


def plan_quotation(
    catalog: Catalog,
    product_id: str,
    params: Mapping[str, Decimal | bool],
    materials: Mapping[str, MaterialInfo],
    calendar: WorkingCalendar,
    calculation_date: date,
    transport_duration_days: Decimal | None = None,
    fallbacks: Mapping[OperationType, Decimal] | None = None,
) -> PlanningResult:
    """Plan one quotation. ``transport_duration_days`` is ``None`` without a ``transport_rates`` row."""
    warnings = raise_for_errors(check_structure(catalog, product_id, None))
    graph = expand_product(catalog, product_id, params, transport_duration_days)
    raise_for_errors(validate_expanded(graph))
    requirements = compute_requirements(graph, params, materials)
    schedule_graph = build_schedule_graph(graph, requirements)
    result = schedule(schedule_graph, fallbacks)
    delivery = None
    if result.total_days is not None:
        delivery = calendar.delivery_date(calculation_date, result.total_days)
    return PlanningResult(
        graph=graph,
        requirements=requirements,
        schedule_graph=schedule_graph,
        schedule=result,
        warnings=warnings,
        calendar=calendar,
        start_date=calendar.start_day(calculation_date),
        delivery_date=delivery,
    )
