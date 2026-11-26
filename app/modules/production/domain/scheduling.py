"""Critical Path Method scheduler (docs/phase2/02-scheduling-engine.md).

``schedule`` validates the graph (V1 to V3), orders it with Kahn's algorithm (ties broken by the
lowest node key), applies optional fallbacks to unknown durations, computes ES and EF in working
days, and derives the total, the critical paths and the stage breakdown.

Decisions where the document is silent:

* Unknown durations: a node whose duration is unknown (and has no fallback) keeps its ``es``
  when all its predecessors are known, and has ``ef = None``. Every node downstream has
  ``es = None`` and ``ef = None``. Unknown is never replaced by zero in the result.
* ``estimate_status`` is ``UNAVAILABLE`` exactly when at least one duration is unknown after
  fallbacks. Any unknown node has a terminal downstream of it (or is one), so the total is then
  unknown too. ``total_days``, the critical path and the stage breakdown are empty, and
  ``known_lower_bound_days`` (unknowns counted as 0, fallbacks counted at their value) is the only
  number. It is a lower bound, not an estimate.
* The chosen critical path starts at the terminal node with the lowest key among those with
  ``EF == total`` and at every step moves to the predecessor with the lowest key among those with
  ``EF == ES`` of the current node. All tied paths are recorded in ``critical_paths`` (chosen one
  first, then lexicographic by the same walk), capped at 100 paths; ``critical_paths_truncated``
  says when the cap was hit.
* The breakdown has an entry (possibly 0) for each of the five stages and sums to the total.
* A fallback is looked up by node type (``OperationType``). Only nodes with an unknown duration
  use it, and they are flagged ``used_fallback``.
* ``stage_windows`` covers the nodes whose ES and EF are both known.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal

from app.modules.production.domain.errors import (
    DagValidationError,
    IssueCode,
    PlanningDataError,
    ValidationIssue,
)
from app.modules.production.domain.graph import adjacency, topological_order
from app.modules.production.domain.model import (
    STAGE_ORDER,
    EstimateStatus,
    OperationType,
    ScheduledNode,
    ScheduleGraph,
    ScheduleResult,
    StageWindow,
)
from app.modules.production.domain.validation import check_graph, raise_for_errors

MAX_RECORDED_PATHS = 100
_ZERO = Decimal(0)


def schedule(
    graph: ScheduleGraph,
    fallbacks: Mapping[OperationType, Decimal] | None = None,
) -> ScheduleResult:
    """Compute the CPM schedule. Raises ``DagValidationError`` for cycles or orphan edges."""
    fallbacks = fallbacks or {}
    for kind, value in fallbacks.items():
        if value < _ZERO:
            raise PlanningDataError("NEGATIVE_DURATION", f"fallback for {kind.value} is negative")
    keys = [n.key for n in graph.nodes]
    if len(set(keys)) != len(keys):
        raise PlanningDataError("DUPLICATE_NODE", "node keys must be unique")
    for node in graph.nodes:
        if node.duration_days is not None and node.duration_days < _ZERO:
            raise PlanningDataError("NEGATIVE_DURATION", f"duration of {node.name} is negative")

    labels = {n.key: n.name for n in graph.nodes}
    issues = check_graph(keys, graph.edges, labels)
    if not keys:
        issues.append(ValidationIssue(IssueCode.NO_TERMINAL, "the graph has no node"))
    raise_for_errors(issues)

    by_key = {n.key: n for n in graph.nodes}
    order, _ = topological_order(keys, graph.edges)
    succ, pred = adjacency(keys, graph.edges)

    duration: dict[str, Decimal | None] = {}
    used_fallback: set[str] = set()
    for key in order:
        node = by_key[key]
        d = node.duration_days
        if d is None and node.node_type in fallbacks:
            d = fallbacks[node.node_type]
            used_fallback.add(key)
        duration[key] = d

    es: dict[str, Decimal | None] = {}
    ef: dict[str, Decimal | None] = {}
    lb_ef: dict[str, Decimal] = {}  # unknown durations counted as 0, for the lower bound only
    for key in order:
        preds = pred[key]
        if not preds:
            start: Decimal | None = _ZERO
        else:
            finishes = [ef[p] for p in preds]
            start = None if any(f is None for f in finishes) else max(f for f in finishes if f is not None)
        d = duration[key]
        es[key] = start
        ef[key] = None if start is None or d is None else start + d
        lb_start = max((lb_ef[p] for p in preds), default=_ZERO)
        lb_ef[key] = lb_start + (d if d is not None else _ZERO)

    terminals = [k for k in keys if not succ[k]]
    unknown_keys = tuple(k for k in order if duration[k] is None)
    lower_bound = max(lb_ef[k] for k in terminals)

    chosen: tuple[str, ...] = ()
    all_paths: tuple[tuple[str, ...], ...] = ()
    truncated = False
    total: Decimal | None = None
    breakdown: dict[OperationType, Decimal] | None = None
    if not unknown_keys:
        finishes_known = {k: ef[k] for k in terminals}
        total = max(v for v in finishes_known.values() if v is not None)
        starts = [k for k in sorted(terminals) if ef[k] == total]
        paths, truncated = _critical_paths(starts, pred, es, ef)
        all_paths = tuple(paths)
        chosen = all_paths[0]
        breakdown = {stage: _ZERO for stage in STAGE_ORDER}
        for key in chosen:
            d = duration[key]
            assert d is not None
            breakdown[by_key[key].node_type] += d

    on_path = set(chosen)
    scheduled = tuple(
        ScheduledNode(
            key=k,
            name=by_key[k].name,
            node_type=by_key[k].node_type,
            duration_days=duration[k],
            used_fallback=k in used_fallback,
            es=es[k],
            ef=ef[k],
            on_critical_path=k in on_path,
        )
        for k in order
    )
    return ScheduleResult(
        estimate_status=EstimateStatus.UNAVAILABLE if unknown_keys else EstimateStatus.AVAILABLE,
        nodes=scheduled,
        total_days=total,
        known_lower_bound_days=lower_bound,
        critical_path=chosen,
        critical_paths=all_paths,
        critical_paths_truncated=truncated,
        stage_breakdown=breakdown,
        stage_windows=_stage_windows(scheduled),
        unknown_node_keys=unknown_keys,
        fallback_node_keys=tuple(k for k in order if k in used_fallback),
    )


def _critical_paths(
    terminals: list[str],
    pred: Mapping[str, list[str]],
    es: Mapping[str, Decimal | None],
    ef: Mapping[str, Decimal | None],
) -> tuple[list[tuple[str, ...]], bool]:
    """All paths from a root to a terminal where every step has ``EF(pred) == ES(node)``.

    Walks backward trying the lowest keys first, so the first path found is the chosen one.
    """
    found: list[tuple[str, ...]] = []
    truncated = False
    # Explicit stack instead of recursion: random graphs can be deep.
    stack: list[tuple[str, tuple[str, ...]]] = [(t, (t,)) for t in reversed(terminals)]
    while stack:
        node, trail = stack.pop()
        candidates = [p for p in pred[node] if ef[p] == es[node]]
        if not candidates:
            if len(found) >= MAX_RECORDED_PATHS:
                truncated = True
                break
            found.append(tuple(reversed(trail)))
            continue
        for p in reversed(candidates):
            stack.append((p, (*trail, p)))
    return found, truncated


def _stage_windows(nodes: tuple[ScheduledNode, ...]) -> dict[OperationType, StageWindow]:
    windows: dict[OperationType, StageWindow] = {}
    for stage in STAGE_ORDER:
        known = [n for n in nodes if n.node_type is stage and n.es is not None and n.ef is not None]
        if known:
            starts = [n.es for n in known if n.es is not None]
            finishes = [n.ef for n in known if n.ef is not None]
            windows[stage] = StageWindow(min(starts), max(finishes))
    return windows


__all__ = ["MAX_RECORDED_PATHS", "DagValidationError", "schedule"]
