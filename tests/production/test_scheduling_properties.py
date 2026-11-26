"""Property tests on random DAGs (scenario 15 and the acceptance criteria of B4).

Hypothesis settings: 300 examples per property, no deadline, default database and shrinking.
"""

import random
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from app.modules.production.domain.model import (
    STAGE_ORDER,
    EstimateStatus,
    OperationType,
    ScheduleGraph,
    ScheduleNode,
)
from app.modules.production.domain.scheduling import schedule

D = Decimal
PROPS = settings(max_examples=300, deadline=None)


@st.composite
def dags(draw: st.DrawFn, allow_unknown: bool = False) -> ScheduleGraph:
    n = draw(st.integers(min_value=1, max_value=14))
    names = draw(st.permutations([f"k{i:02d}" for i in range(n)]))  # key order unrelated to topology
    duration = st.integers(min_value=0, max_value=40).map(lambda q: D(q) / D(4))  # quarter days
    if allow_unknown:
        duration = st.one_of(duration, st.none())
    types = st.sampled_from(list(OperationType))
    nodes = tuple(ScheduleNode(names[i], f"node {names[i]}", draw(types), draw(duration)) for i in range(n))
    pairs = [(i, j) for i in range(n) for j in range(i + 1, n)]
    chosen = draw(st.lists(st.sampled_from(pairs), unique=True, max_size=3 * n)) if pairs else []
    edges = tuple((names[i], names[j]) for i, j in chosen)  # only forward pairs, so it is acyclic
    return ScheduleGraph(nodes, edges)


def predecessors(graph: ScheduleGraph) -> dict[str, list[str]]:
    pred: dict[str, list[str]] = {n.key: [] for n in graph.nodes}
    for a, b in graph.edges:
        pred[b].append(a)
    return pred


@PROPS
@given(dags())
def test_cpm_invariants(graph: ScheduleGraph) -> None:
    result = schedule(graph)
    assert result.estimate_status is EstimateStatus.AVAILABLE
    pred = predecessors(graph)
    nodes = result.node_by_key
    for key, node in nodes.items():
        assert node.es is not None and node.ef is not None and node.duration_days is not None
        assert node.ef == node.es + node.duration_days  # EF = ES + D
        assert node.ef >= node.es  # scenario 15
        for p in pred[key]:
            assert node.es >= (nodes[p].ef or D(-1))  # ES >= EF of every predecessor
        assert node.es == max((nodes[p].ef or D(0) for p in pred[key]), default=D(0))
    terminals = [k for k in nodes if all(a != k for a, _ in graph.edges)]
    assert result.total_days == max(nodes[k].ef or D(0) for k in terminals)
    assert result.known_lower_bound_days == result.total_days


@PROPS
@given(dags())
def test_critical_path_sums_to_total_and_is_a_real_path(graph: ScheduleGraph) -> None:
    result = schedule(graph)
    nodes = result.node_by_key
    edges = set(graph.edges)
    assert result.total_days is not None
    assert result.critical_paths[0] == result.critical_path
    for path in result.critical_paths:
        assert sum((nodes[k].duration_days or D(0) for k in path), D(0)) == result.total_days
        assert nodes[path[0]].es == D(0)
        assert nodes[path[-1]].ef == result.total_days
        assert all((a, b) in edges for a, b in zip(path, path[1:], strict=False))
        assert all(nodes[a].ef == nodes[b].es for a, b in zip(path, path[1:], strict=False))
    assert len(set(result.critical_paths)) == len(result.critical_paths)
    assert {k for k, v in nodes.items() if v.on_critical_path} == set(result.critical_path)


@PROPS
@given(dags())
def test_stage_breakdown_adds_up_to_total(graph: ScheduleGraph) -> None:
    result = schedule(graph)
    assert result.stage_breakdown is not None
    assert list(result.stage_breakdown) == list(STAGE_ORDER)
    assert sum(result.stage_breakdown.values()) == result.total_days


@PROPS
@given(dags(), st.randoms(use_true_random=False))
def test_result_does_not_depend_on_input_order(graph: ScheduleGraph, rnd: random.Random) -> None:
    nodes = list(graph.nodes)
    edges = list(graph.edges)
    rnd.shuffle(nodes)
    rnd.shuffle(edges)
    assert schedule(ScheduleGraph(tuple(nodes), tuple(edges))) == schedule(graph)


@PROPS
@given(dags(allow_unknown=True))
def test_unknown_durations_propagate_and_are_never_zero(graph: ScheduleGraph) -> None:
    result = schedule(graph)
    pred = predecessors(graph)
    nodes = result.node_by_key
    unknown = {n.key for n in graph.nodes if n.duration_days is None}

    def tainted(key: str) -> bool:  # an unknown node itself or any ancestor is unknown
        return key in unknown or any(tainted(p) for p in pred[key])

    if not unknown:
        assert result.estimate_status is EstimateStatus.AVAILABLE
        return
    assert result.estimate_status is EstimateStatus.UNAVAILABLE
    assert result.total_days is None and result.stage_breakdown is None and result.critical_path == ()
    for key, node in nodes.items():
        assert node.duration_days is None or key not in unknown
        if tainted(key):
            assert node.ef is None
        if any(tainted(p) for p in pred[key]):
            assert node.es is None
        if not tainted(key):
            assert node.es is not None and node.ef is not None
    # The lower bound never exceeds the total of any completion of the unknown durations.
    filled = ScheduleGraph(
        tuple(
            ScheduleNode(n.key, n.name, n.node_type, D(2) if n.duration_days is None else n.duration_days)
            for n in graph.nodes
        ),
        graph.edges,
    )
    assert result.known_lower_bound_days <= (schedule(filled).total_days or D(0))
    # Known nodes keep the values they would have in the completed schedule.
    completed = schedule(filled).node_by_key
    for key, node in nodes.items():
        if not tainted(key):
            assert (node.es, node.ef) == (completed[key].es, completed[key].ef)


@PROPS
@given(dags(allow_unknown=True), st.integers(min_value=0, max_value=20))
def test_fallback_for_every_type_makes_the_estimate_available(graph: ScheduleGraph, days: int) -> None:
    fallbacks = {t: D(days) for t in OperationType}
    result = schedule(graph, fallbacks)
    assert result.estimate_status is EstimateStatus.AVAILABLE
    flagged = {k for k, n in result.node_by_key.items() if n.used_fallback}
    assert flagged == {n.key for n in graph.nodes if n.duration_days is None}
    assert set(result.fallback_node_keys) == flagged
