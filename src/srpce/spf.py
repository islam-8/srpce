"""Shortest-path-first computation with complete ECMP support.

:func:`spf` runs Dijkstra on the directed multigraph and records *every* equal-cost
parent edge, producing a shortest-path DAG. :class:`SpfTree` exposes that DAG in the
ways the rest of the engine needs it: the set of edges used towards a destination
(ECMP forwarding view), first hops, path counts and deterministic path enumeration.
"""

from __future__ import annotations

import heapq
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from typing import Final

from .model import Edge, Failure, Topology, metric_attr

EdgeFilter = Callable[[Edge], bool]

DEFAULT_PATH_LIMIT: Final = 10_000


class SpfTree:
    """Shortest-path tree rooted at ``source`` that keeps all equal-cost parents."""

    __slots__ = ("_dag_cache", "_parents", "dist", "metric", "source")

    def __init__(
        self,
        source: str,
        metric: str,
        dist: dict[str, int],
        parents: dict[str, tuple[Edge, ...]],
    ) -> None:
        self.source = source
        self.metric = metric
        self.dist = dist
        self._parents = parents
        self._dag_cache: dict[str, dict[str, Edge]] = {}

    def reachable(self, node: str) -> bool:
        return node in self.dist

    def parents_of(self, node: str) -> tuple[Edge, ...]:
        """Edges that enter ``node`` on some shortest path from the source."""
        return self._parents.get(node, ())

    def dag(self, dst: str) -> Mapping[str, Edge]:
        """Edges (by id) lying on at least one shortest path ``source -> dst``.

        This is precisely the set of edges that hop-by-hop ECMP forwarding towards
        ``dst`` can use, starting at the source. The result is cached and must be
        treated as read-only.
        """
        cached = self._dag_cache.get(dst)
        if cached is not None:
            return cached
        found: dict[str, Edge] = {}
        if dst in self.dist:
            seen = {dst}
            stack = [dst]
            while stack:
                node = stack.pop()
                for edge in self._parents.get(node, ()):
                    found[edge.id] = edge
                    if edge.src not in seen:
                        seen.add(edge.src)
                        stack.append(edge.src)
        self._dag_cache[dst] = found
        return found

    def first_hops(self, dst: str) -> tuple[Edge, ...]:
        """ECMP next-hop edges of the source towards ``dst`` (sorted by edge id)."""
        hops = (edge for edge in self.dag(dst).values() if edge.src == self.source)
        return tuple(sorted(hops, key=lambda edge: edge.id))

    def path_count(self, dst: str) -> int:
        """Number of distinct shortest paths ``source -> dst`` (0 if unreachable)."""
        if dst not in self.dist:
            return 0
        if dst == self.source:
            return 1
        dag = self.dag(dst)
        nodes = {self.source} | {edge.dst for edge in dag.values()}
        counts: dict[str, int] = {self.source: 1}
        for node in sorted(nodes, key=lambda n: self.dist[n]):
            if node != self.source:
                counts[node] = sum(counts[edge.src] for edge in self._parents[node])
        return counts[dst]

    def iter_paths(self, dst: str, limit: int = DEFAULT_PATH_LIMIT) -> Iterator[tuple[Edge, ...]]:
        """Yield shortest paths ``source -> dst`` in lexicographic edge-id order."""
        if dst not in self.dist or dst == self.source:
            return
        children: dict[str, list[Edge]] = defaultdict(list)
        for edge in self.dag(dst).values():
            children[edge.src].append(edge)
        for edges in children.values():
            edges.sort(key=lambda edge: edge.id)
        produced = 0
        stack: list[tuple[str, tuple[Edge, ...]]] = [(self.source, ())]
        while stack:
            node, prefix = stack.pop()
            if node == dst:
                yield prefix
                produced += 1
                if produced >= limit:
                    return
                continue
            for edge in reversed(children.get(node, [])):
                stack.append((edge.dst, (*prefix, edge)))

    def shortest_path(self, dst: str) -> tuple[Edge, ...] | None:
        """The canonical (lexicographically first) shortest path, or ``None``."""
        return next(self.iter_paths(dst, 1), None)


def spf(
    topo: Topology,
    source: str,
    metric: str = "igp",
    *,
    failure: Failure | None = None,
    blocked_edges: frozenset[str] = frozenset(),
    blocked_nodes: frozenset[str] = frozenset(),
    edge_filter: EdgeFilter | None = None,
) -> SpfTree:
    """Compute the shortest-path DAG from ``source``.

    Args:
        topo: the topology.
        source: root of the computation.
        metric: ``igp``, ``te`` or ``delay``.
        failure: links/nodes treated as down.
        blocked_edges: directed edge ids that may not be used.
        blocked_nodes: nodes that may not be entered (the source itself is always allowed).
        edge_filter: predicate; edges for which it returns ``False`` are pruned.
    """
    attr = metric_attr(metric)
    topo.node(source)
    dist: dict[str, int] = {source: 0}
    parents: dict[str, list[Edge]] = {}
    heap: list[tuple[int, str]] = [(0, source)]
    settled: set[str] = set()
    while heap:
        distance, node = heapq.heappop(heap)
        if node in settled:
            continue
        settled.add(node)
        for edge in topo.out_edges(node):
            if failure is not None and failure.blocks(edge):
                continue
            if edge.id in blocked_edges or edge.dst in blocked_nodes:
                continue
            if edge_filter is not None and not edge_filter(edge):
                continue
            candidate = distance + int(getattr(edge, attr))
            known = dist.get(edge.dst)
            if known is None or candidate < known:
                dist[edge.dst] = candidate
                parents[edge.dst] = [edge]
                heapq.heappush(heap, (candidate, edge.dst))
            elif candidate == known:
                parents[edge.dst].append(edge)
    frozen = {
        node: tuple(sorted(edges, key=lambda edge: edge.id)) for node, edges in parents.items()
    }
    return SpfTree(source, metric, dist, frozen)


class FibCache:
    """Memoises SPF trees per ``(source, metric, failure)``.

    A tree computed with a failure models the *converged* forwarding state of the
    network after that failure; a tree without a failure is the pre-failure FIB.
    """

    def __init__(self, topo: Topology) -> None:
        self.topo = topo
        self._trees: dict[tuple[str, str, Failure | None], SpfTree] = {}

    def tree(self, source: str, metric: str = "igp", failure: Failure | None = None) -> SpfTree:
        effective = failure if failure is not None and not failure.is_empty else None
        key = (source, metric, effective)
        tree = self._trees.get(key)
        if tree is None:
            tree = spf(self.topo, source, metric, failure=effective)
            self._trees[key] = tree
        return tree
