"""Small directed-graph helpers (Kahn order, cycle finding) shared by validation and scheduling."""

from __future__ import annotations

import heapq
from collections.abc import Iterable


def adjacency(
    keys: Iterable[str], edges: Iterable[tuple[str, str]]
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Return ``(successors, predecessors)`` with sorted, de-duplicated neighbor lists.

    Edges whose ends are not in ``keys`` are ignored here (rule V3 reports them separately).
    """
    known = set(keys)
    succ: dict[str, set[str]] = {k: set() for k in known}
    pred: dict[str, set[str]] = {k: set() for k in known}
    for a, b in edges:
        if a in known and b in known:
            succ[a].add(b)
            pred[b].add(a)
    return ({k: sorted(v) for k, v in succ.items()}, {k: sorted(v) for k, v in pred.items()})


def topological_order(keys: Iterable[str], edges: Iterable[tuple[str, str]]) -> tuple[list[str], list[str]]:
    """Kahn's algorithm. Ties are broken by the lowest key, so the order is deterministic.

    Returns ``(order, leftover)``. ``leftover`` is non-empty exactly when a cycle exists.
    """
    succ, pred = adjacency(keys, edges)
    indegree = {k: len(v) for k, v in pred.items()}
    ready = [k for k, d in indegree.items() if d == 0]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        node = heapq.heappop(ready)
        order.append(node)
        for nxt in succ[node]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(ready, nxt)
    leftover = sorted(k for k in succ if k not in set(order))
    return order, leftover


def find_cycle(keys: Iterable[str], edges: Iterable[tuple[str, str]]) -> tuple[str, ...] | None:
    """Return the keys of one cycle (rotated to start at the lowest key), or ``None``.

    A self edge is a cycle of length one.
    """
    edge_list = list(edges)
    for a, b in edge_list:
        if a == b:
            return (a,)
    _, leftover = topological_order(keys, edge_list)
    if not leftover:
        return None
    residual = set(leftover)
    _, pred = adjacency(residual, edge_list)
    # Every node left over by Kahn's algorithm still has a predecessor among the leftovers, so
    # walking backward (always to the lowest predecessor) must repeat a node, which closes a cycle.
    position: dict[str, int] = {}
    path: list[str] = []
    node = leftover[0]
    while node not in position:
        position[node] = len(path)
        path.append(node)
        node = pred[node][0]
    cycle = path[position[node] :][::-1]
    start = cycle.index(min(cycle))
    return tuple(cycle[start:] + cycle[:start])


def ancestors(key: str, predecessors: dict[str, list[str]]) -> set[str]:
    seen: set[str] = set()
    stack = list(predecessors.get(key, ()))
    while stack:
        node = stack.pop()
        if node not in seen:
            seen.add(node)
            stack.extend(predecessors.get(node, ()))
    return seen
