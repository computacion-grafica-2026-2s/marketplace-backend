"""JSON-ready snapshots built from the planning result (stored once, never edited later).

Decimals become canonical decimal strings. Nothing here touches the database.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from app.core.config import Settings
from app.modules.materials.service import TransportInfo
from app.modules.production.domain.model import OperationType
from app.modules.production.domain.planning import PlanningResult
from app.modules.products.constants import canonical_decimal
from app.modules.quotations.pricing import RULE_VERSION

SCHEDULE_SNAPSHOT_VERSION = 1
LOWER_BOUND_NOTE = "lower bound of the known durations, not an estimate and never a delivery time"
ESTIMATE_DISCLAIMER = (
    "Planning estimate in working days, not a carrier commitment. Transportation time is counted in "
    "working days as an approximation."
)


def dec(value: Decimal | None) -> str | None:
    return None if value is None else canonical_decimal(value)


def schedule_snapshot(plan: PlanningResult) -> dict[str, Any]:
    result = plan.schedule
    graph_nodes = plan.graph.nodes_by_key
    nodes: list[dict[str, Any]] = []
    for node in result.nodes:
        expanded = graph_nodes.get(node.key)
        nodes.append(
            {
                "key": node.key,
                "name": node.name,
                "type": node.node_type.value,
                "operation_id": None if expanded is None else expanded.operation_id,
                "multiplicity": None if expanded is None else dec(expanded.multiplicity),
                "duration_days": dec(node.duration_days),
                "used_fallback": node.used_fallback,
                "es": dec(node.es),
                "ef": dec(node.ef),
                "on_critical_path": node.on_critical_path,
            }
        )
    breakdown = result.stage_breakdown
    return {
        "version": SCHEDULE_SNAPSHOT_VERSION,
        "estimate_status": result.estimate_status.value,
        "total_days": dec(result.total_days),
        "known_lower_bound_days": dec(result.known_lower_bound_days),
        "known_lower_bound_note": LOWER_BOUND_NOTE,
        "start_date": plan.start_date.isoformat(),
        "delivery_date": None if plan.delivery_date is None else plan.delivery_date.isoformat(),
        "calendar": plan.calendar.to_snapshot(),
        "nodes": nodes,
        "edges": [list(edge) for edge in plan.schedule_graph.edges],
        "skipped_operation_keys": list(plan.graph.skipped_keys),
        "critical_path": list(result.critical_path),
        "critical_paths": [list(path) for path in result.critical_paths],
        "critical_paths_truncated": result.critical_paths_truncated,
        "stage_breakdown": None
        if breakdown is None
        else {stage.value: dec(breakdown.get(stage, Decimal(0))) for stage in OperationType},
        "stage_windows": {
            stage.value: {"first_start": dec(window.first_start), "last_finish": dec(window.last_finish)}
            for stage, window in result.stage_windows.items()
        },
        "unknown_node_keys": list(result.unknown_node_keys),
        "fallback_node_keys": list(result.fallback_node_keys),
        "warnings": [
            {"code": w.code.value, "message": w.message, "subjects": list(w.subjects)} for w in plan.warnings
        ],
    }


def assumptions_snapshot(
    *,
    settings: Settings,
    plan: PlanningResult,
    validity_days: int,
    currency: str,
    calculation_date: date,
    calculated_at: datetime,
    transport: TransportInfo,
    fallbacks: dict[str, Decimal],
    run: int,
) -> dict[str, Any]:
    return {
        "rule_version": RULE_VERSION,
        "run": run,
        "calculated_at": calculated_at.isoformat(),
        "calculation_date": calculation_date.isoformat(),
        "start_date": plan.start_date.isoformat(),
        "validity_days": validity_days,
        "currency": currency,
        "calendar": plan.calendar.to_snapshot(),
        "policy": {
            "confirmation_shortfall_policy": settings.CONFIRMATION_SHORTFALL_POLICY,
            "confirmation_requires_review": settings.CONFIRMATION_REQUIRES_REVIEW,
        },
        "fallbacks": {key: canonical_decimal(value) for key, value in sorted(fallbacks.items())},
        "fallbacks_used": list(plan.schedule.fallback_node_keys),
        "transport": {
            "match": transport.match,
            "country_code": transport.country_code,
            "region_code": transport.region_code,
            "duration_days": dec(transport.duration_days),
            "price": dec(transport.price),
            "currency": transport.currency,
        },
        "estimate_disclaimer": ESTIMATE_DISCLAIMER,
    }
