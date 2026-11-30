"""Segment lists: SID types, ECMP-aware path encoding and a forwarding simulator.

SR-MPLS semantics modelled here (RFC 8402, RFC 8660):

* A **node segment** (prefix SID of a router's loopback) is forwarded hop by hop along
  *all* IGP shortest paths towards that router (ECMP). It is popped at the penultimate
  hop or at the router itself.
* An **adjacency segment** is local to the router that advertises it and forces the
  packet over one specific outgoing link.

Consequently a single node SID can only express a path if that path is the (unique, or
fully acceptable) IGP shortest path. :func:`encode_path` finds the shortest segment
list that makes the network forward exactly (or acceptably) along a desired path, and
:func:`simulate_forwarding` independently replays any segment list to prove it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Final

from .errors import ConstraintError, SrpceError
from .model import Edge, Failure, Path, Topology
from .spf import EdgeFilter, FibCache

MAX_SIMULATED_PATHS: Final = 10_000


class EncodeMode(str, Enum):
    """How strictly a segment list must pin the intended path."""

    #: The network must forward along exactly the intended path (no ECMP spraying).
    EXACT = "exact"
    #: A node SID is accepted when *every* ECMP branch it can take is acceptable.
    ECMP_SAFE = "ecmp-safe"


@dataclass(frozen=True, slots=True)
class NodeSegment:
    """Prefix/node SID: follow the IGP shortest path(s) to ``node``."""

    node: str
    label: int

    @property
    def kind(self) -> str:
        return "node"

    def describe(self) -> str:
        return f"node {self.node} ({self.label})"


@dataclass(frozen=True, slots=True)
class AdjSegment:
    """Adjacency SID: take one specific link out of ``node``."""

    edge_id: str
    node: str
    neighbor: str
    label: int

    @property
    def kind(self) -> str:
        return "adjacency"

    def describe(self) -> str:
        return (
            f"adj {self.node}->{self.neighbor} via {self.edge_id.split(':', 1)[1]} ({self.label})"
        )


Segment = NodeSegment | AdjSegment
SidList = tuple[Segment, ...]


def node_segment(topo: Topology, node: str) -> NodeSegment:
    """Build the node segment of ``node`` using the domain SRGB."""
    return NodeSegment(node=node, label=topo.label(node))


def adj_segment(topo: Topology, edge: Edge) -> AdjSegment:
    """Build the adjacency segment of directed ``edge``."""
    topo.edge(edge.id)
    return AdjSegment(edge_id=edge.id, node=edge.src, neighbor=edge.dst, label=edge.adj_sid)


def segment_labels(segments: Sequence[Segment]) -> list[int]:
    """MPLS labels of a segment list, top of stack first."""
    return [segment.label for segment in segments]


def _allow_all(_edge: Edge) -> bool:
    return True


def _node_segment_valid(
    cache: FibCache, sub: Sequence[Edge], mode: EncodeMode, allowed: EdgeFilter
) -> bool:
    """Can one node SID carry traffic from ``sub[0].src`` to ``sub[-1].dst`` along ``sub``?"""
    start, end = sub[0].src, sub[-1].dst
    tree = cache.tree(start, "igp")
    distance = tree.dist.get(end)
    if distance is None or sum(edge.igp_metric for edge in sub) != distance:
        return False  # the intended sub-path is not an IGP shortest path
    dag = tree.dag(end)
    if mode is EncodeMode.EXACT:
        return len(dag) == len(sub) and all(edge.id in dag for edge in sub)
    return all(allowed(edge) for edge in dag.values())


def encode_path(
    topo: Topology,
    edges: Sequence[Edge],
    *,
    mode: EncodeMode = EncodeMode.EXACT,
    edge_ok: EdgeFilter | None = None,
    fib: FibCache | None = None,
) -> SidList:
    """Encode ``edges`` as the shortest valid segment list.

    The algorithm is greedy: from the current position it takes the *farthest* node on
    the path that a single node SID can reach legitimately; if even the next node cannot
    be reached by a node SID it falls back to the adjacency SID of the next link. Validity
    of a node segment is prefix-closed (a sub-path of a unique shortest path is itself a
    unique shortest path), so greedy extension yields a minimum-length list.

    Args:
        topo: the topology.
        edges: the intended path as consecutive directed edges.
        mode: :attr:`EncodeMode.EXACT` pins the exact path; :attr:`EncodeMode.ECMP_SAFE`
            also accepts node SIDs whose ECMP branches are all allowed by ``edge_ok``.
        edge_ok: acceptance predicate for ECMP-safe mode (ignored in exact mode).
        fib: optional SPF cache shared between calls.
    """
    if not edges:
        raise ConstraintError("cannot encode an empty path")
    cache = fib if fib is not None else FibCache(topo)
    allowed = edge_ok if edge_ok is not None else _allow_all
    nodes = [edges[0].src, *(edge.dst for edge in edges)]
    total = len(edges)
    segments: list[Segment] = []
    position = 0
    while position < total:
        reach = None
        for end in range(total, position, -1):
            if _node_segment_valid(cache, edges[position:end], mode, allowed):
                reach = end
                break
        if reach is None:
            segments.append(adj_segment(topo, edges[position]))
            position += 1
        else:
            segments.append(node_segment(topo, nodes[reach]))
            position = reach
    return tuple(segments)


@dataclass(frozen=True)
class ForwardingResult:
    """Outcome of replaying a segment list through the network."""

    paths: tuple[tuple[str, ...], ...]
    end_nodes: frozenset[str]
    dropped: tuple[str, ...]

    def path_costs(self, topo: Topology, metric: str = "igp") -> tuple[int, ...]:
        """Cost of every delivered path under ``metric``."""
        return tuple(sum(topo.edge(eid).metric(metric) for eid in ids) for ids in self.paths)


def simulate_forwarding(
    topo: Topology,
    head_end: str,
    segments: Sequence[Segment],
    *,
    fib: FibCache | None = None,
    fib_failure: Failure | None = None,
    down: Failure | None = None,
    max_paths: int = MAX_SIMULATED_PATHS,
) -> ForwardingResult:
    """Replay ``segments`` starting at ``head_end`` and return every forwarding path.

    Two failure views are kept apart on purpose:

    * ``fib_failure`` selects the topology the *routing tables* (node-SID forwarding)
      were computed on. ``None`` means the pre-failure FIB; a failure models the
      converged FIB after the IGP has reacted.
    * ``down`` lists elements that are physically dead. A packet that is forwarded onto
      a dead element is dropped.

    TI-LFA repair validation therefore uses ``fib_failure=None, down=failure`` (the
    network has not converged yet), whereas post-convergence analysis uses
    ``fib_failure=failure, down=failure``.
    """
    cache = fib if fib is not None else FibCache(topo)
    states: list[tuple[str, tuple[str, ...]]] = [(head_end, ())]
    dropped: list[str] = []
    for segment in segments:
        following: list[tuple[str, tuple[str, ...]]] = []
        for node, trail in states:
            if isinstance(segment, NodeSegment):
                if node == segment.node:
                    following.append((node, trail))
                    continue
                tree = cache.tree(node, "igp", fib_failure)
                if segment.node not in tree.dist:
                    dropped.append(f"{node}: no route to node SID of {segment.node}")
                    continue
                for edges in tree.iter_paths(segment.node, max_paths):
                    dead = next((e for e in edges if down is not None and down.blocks(e)), None)
                    if dead is not None:
                        dropped.append(
                            f"{node}->{segment.node}: forwarded onto failed element {dead.id}"
                        )
                        continue
                    following.append((segment.node, (*trail, *(e.id for e in edges))))
            else:
                if node != segment.node:
                    dropped.append(
                        f"{node}: adjacency SID {segment.label} belongs to {segment.node}"
                    )
                    continue
                edge = topo.edge(segment.edge_id)
                if down is not None and down.blocks(edge):
                    dropped.append(f"{node}: adjacency {edge.id} is down")
                    continue
                following.append((edge.dst, (*trail, edge.id)))
            if len(following) > max_paths:
                raise ConstraintError(
                    f"segment list expands to more than {max_paths} ECMP paths; "
                    "refusing to enumerate"
                )
        states = following
    return ForwardingResult(
        paths=tuple(trail for _, trail in states),
        end_nodes=frozenset(node for node, _ in states),
        dropped=tuple(dropped),
    )


def verify_encoding(
    topo: Topology,
    path: Path,
    segments: Sequence[Segment],
    *,
    mode: EncodeMode = EncodeMode.EXACT,
    edge_ok: EdgeFilter | None = None,
    fib: FibCache | None = None,
) -> None:
    """Prove that ``segments`` realises ``path`` by simulation.

    Raises:
        SrpceError: the segment list does not behave as intended (an internal
            consistency failure that should never occur for encoder output).
    """
    allowed = edge_ok if edge_ok is not None else _allow_all
    result = simulate_forwarding(topo, path.src, segments, fib=fib)
    if result.dropped:
        raise SrpceError(f"segment list drops traffic: {'; '.join(result.dropped)}")
    if result.end_nodes != {path.dst}:
        raise SrpceError(f"segment list ends at {sorted(result.end_nodes)} instead of {path.dst!r}")
    intended = path.edge_ids
    if mode is EncodeMode.EXACT:
        if set(result.paths) != {intended}:
            raise SrpceError("exact segment list does not pin the intended path")
        return
    if intended not in result.paths:
        raise SrpceError("ECMP-safe segment list does not include the intended path")
    # Every branch of a node segment has the same IGP cost, so once the intended path is
    # among the delivered paths all branches are equal-cost; only acceptability remains.
    for ids in result.paths:
        if any(not allowed(topo.edge(eid)) for eid in ids):
            raise SrpceError("ECMP-safe segment list contains a branch that violates constraints")
