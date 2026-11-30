"""TI-LFA (Topology-Independent Loop-Free Alternate) analysis for SR-MPLS.

For every router acting as *point of local repair* (PLR), every protected outgoing link
and every destination whose primary path uses that link, this module computes the repair
the PLR would install (RFC 9855):

1. Compute the **post-convergence** shortest path from the PLR to the destination in the
   topology with the protected element removed; that is where traffic will end up once
   the IGP converges, so following it during the repair window avoids transient
   re-routing and micro-loops.
2. Encode that path as a segment list that is safe to use **before** convergence: every
   node segment must not be able to cross the protected element on any ECMP branch of
   the *pre-failure* FIB. This is the segment-list view of the RFC's P-space / Q-space
   construction; the encoder places node SIDs as far as the P-space/PQ-node rules allow
   and uses adjacency SIDs to bridge from P to Q otherwise.
3. If the PLR already has an equal-cost alternative that provably avoids the failure,
   the destination is protected by plain ECMP and needs no repair list.

The encoder works on the actual post-convergence path, so any destination that is still
reachable after the failure always receives a repair (the "topology independent" claim).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from .errors import ConstraintError
from .model import Edge, Failure, Topology
from .segments import (
    EncodeMode,
    NodeSegment,
    SidList,
    encode_path,
    node_segment,
    simulate_forwarding,
)
from .spf import FibCache

PROTECTION_MODES: Final = ("link", "node", "srlg")
DEFAULT_POSTCONV_PATHS: Final = 8

STATUS_REPAIR: Final = "repair"
STATUS_ECMP: Final = "ecmp"
STATUS_NONE: Final = "unprotected"


_SHAPES: Final[dict[tuple[str, ...], str]] = {
    ("node",): "pq-node",
    ("adjacency",): "adjacency",
    ("node", "adjacency"): "p+q-adjacent",
    ("adjacency", "node"): "adjacency+pq",
    ("node", "node"): "distant-pq",
}


@dataclass(frozen=True)
class Protection:
    """Protection state of one (PLR, protected link, destination) triple."""

    plr: str
    protected_edge: str
    destination: str
    requested_mode: str
    applied_mode: str
    status: str
    backup_edges: tuple[str, ...]
    repair: SidList
    backup_path: tuple[str, ...]
    primary_cost: int
    backup_cost: int
    reason: str = ""

    @property
    def protected(self) -> bool:
        return self.status != STATUS_NONE

    @property
    def depth(self) -> int:
        """Number of labels the PLR must impose for the repair."""
        return len(self.repair)

    @property
    def stretch(self) -> int:
        """Extra IGP cost of the backup path compared to the primary path."""
        return self.backup_cost - self.primary_cost

    @property
    def repair_type(self) -> str:
        """Shape of the repair list, named after the RFC 9855 case it corresponds to."""
        if self.status == STATUS_ECMP:
            return "ecmp"
        if self.status == STATUS_NONE:
            return "none"
        shape = tuple(segment.kind for segment in self.repair)
        return _SHAPES.get(shape, "multi-segment")


def protection_failure(topo: Topology, edge: Edge, mode: str) -> tuple[Failure, str]:
    """Failure scenario protected against for ``edge`` and the mode actually applied.

    SRLG protection degrades to link protection when the link carries no SRLG.
    """
    if mode not in PROTECTION_MODES:
        raise ConstraintError(
            f"unknown protection mode {mode!r}; use {', '.join(PROTECTION_MODES)}"
        )
    if mode == "node":
        return Failure(nodes=frozenset({edge.dst}), name=f"node:{edge.dst}"), "node"
    links = {edge.link_id}
    applied = "link"
    if mode == "srlg" and edge.srlgs:
        for srlg in edge.srlgs:
            links |= topo.srlg_links(srlg)
        applied = "srlg"
    return Failure(links=frozenset(links), name=f"{applied}:{edge.link_id}"), applied


def _downstream_clean(dag: Mapping[str, Edge], start: str, failure: Failure) -> bool:
    """True when no edge reachable from ``start`` inside the ECMP DAG is affected."""
    children: dict[str, list[Edge]] = defaultdict(list)
    for edge in dag.values():
        children[edge.src].append(edge)
    seen = {start}
    stack = [start]
    while stack:
        node = stack.pop()
        for edge in children.get(node, ()):
            if failure.blocks(edge):
                return False
            if edge.dst not in seen:
                seen.add(edge.dst)
                stack.append(edge.dst)
    return True


def _strip_terminal(segments: SidList, destination: str) -> SidList:
    """Drop a trailing node segment of the destination.

    The packet being protected already carries the destination's node SID underneath the
    repair list, so repeating it would only waste label depth.
    """
    if segments and isinstance(segments[-1], NodeSegment) and segments[-1].node == destination:
        return segments[:-1]
    return segments


def compute_protection(
    topo: Topology,
    fib: FibCache,
    plr: str,
    edge: Edge,
    destination: str,
    mode: str = "link",
    *,
    max_postconv_paths: int = DEFAULT_POSTCONV_PATHS,
) -> Protection | None:
    """Compute the protection of ``destination`` against failure of ``edge`` at ``plr``.

    Returns ``None`` when ``edge`` is not on any primary shortest path from ``plr`` to
    ``destination`` (nothing to protect).
    """
    if mode not in PROTECTION_MODES:
        raise ConstraintError(
            f"unknown protection mode {mode!r}; use {', '.join(PROTECTION_MODES)}"
        )
    if edge.src != plr:
        raise ConstraintError(f"edge {edge.id} does not leave {plr}")
    primary = fib.tree(plr, "igp")
    if destination == plr or destination not in primary.dist:
        return None
    first_hops = primary.first_hops(destination)
    if all(hop.id != edge.id for hop in first_hops):
        return None

    effective = "link" if mode == "node" and destination == edge.dst else mode
    failure, applied = protection_failure(topo, edge, effective)
    primary_cost = primary.dist[destination]

    dag = primary.dag(destination)
    clean = [
        hop
        for hop in first_hops
        if not failure.blocks(hop) and _downstream_clean(dag, hop.dst, failure)
    ]
    if clean:
        return Protection(
            plr=plr,
            protected_edge=edge.id,
            destination=destination,
            requested_mode=mode,
            applied_mode=applied,
            status=STATUS_ECMP,
            backup_edges=tuple(hop.id for hop in clean),
            repair=(),
            backup_path=(),
            primary_cost=primary_cost,
            backup_cost=primary_cost,
        )

    converged = fib.tree(plr, "igp", failure)
    if destination not in converged.dist:
        return Protection(
            plr=plr,
            protected_edge=edge.id,
            destination=destination,
            requested_mode=mode,
            applied_mode=applied,
            status=STATUS_NONE,
            backup_edges=(),
            repair=(),
            backup_path=(),
            primary_cost=primary_cost,
            backup_cost=0,
            reason=f"{destination} is unreachable once {failure.label} fails",
        )

    def survives(candidate: Edge) -> bool:
        return not failure.blocks(candidate)

    best: tuple[tuple[int, tuple[str, ...]], tuple[Edge, ...], SidList] | None = None
    for path in converged.iter_paths(destination, max_postconv_paths):
        segments = encode_path(topo, path, mode=EncodeMode.ECMP_SAFE, edge_ok=survives, fib=fib)
        repair = _strip_terminal(segments, destination)
        key = (len(repair), tuple(step.id for step in path))
        if best is None or key < best[0]:
            best = (key, path, repair)
    if best is None:  # pragma: no cover - a reachable destination always has a path
        raise ConstraintError("internal error: reachable destination without a path")
    _, chosen, repair = best
    return Protection(
        plr=plr,
        protected_edge=edge.id,
        destination=destination,
        requested_mode=mode,
        applied_mode=applied,
        status=STATUS_REPAIR,
        backup_edges=(chosen[0].id,),
        repair=repair,
        backup_path=(chosen[0].src, *(step.dst for step in chosen)),
        primary_cost=primary_cost,
        backup_cost=converged.dist[destination],
    )


@dataclass(frozen=True)
class CoverageReport:
    """Result of analysing every (PLR, protected link, destination) triple."""

    topology: str
    mode: str
    protections: tuple[Protection, ...]

    @property
    def total(self) -> int:
        return len(self.protections)

    @property
    def repaired(self) -> int:
        return sum(1 for p in self.protections if p.status == STATUS_REPAIR)

    @property
    def ecmp(self) -> int:
        return sum(1 for p in self.protections if p.status == STATUS_ECMP)

    @property
    def unprotected(self) -> tuple[Protection, ...]:
        return tuple(p for p in self.protections if p.status == STATUS_NONE)

    @property
    def coverage_pct(self) -> float:
        if not self.protections:
            return 100.0
        return 100.0 * (self.total - len(self.unprotected)) / self.total

    @property
    def depth_histogram(self) -> dict[int, int]:
        """Repair-list length -> number of repairs of that length."""
        counts = Counter(p.depth for p in self.protections if p.status == STATUS_REPAIR)
        return dict(sorted(counts.items()))

    @property
    def max_depth(self) -> int:
        return max(self.depth_histogram, default=0)

    @property
    def average_depth(self) -> float:
        repairs = [p.depth for p in self.protections if p.status == STATUS_REPAIR]
        return sum(repairs) / len(repairs) if repairs else 0.0

    @property
    def type_histogram(self) -> dict[str, int]:
        counts = Counter(p.repair_type for p in self.protections)
        return dict(sorted(counts.items()))

    @property
    def average_stretch(self) -> float:
        repairs = [p.stretch for p in self.protections if p.status == STATUS_REPAIR]
        return sum(repairs) / len(repairs) if repairs else 0.0

    def msd_violations(self, topo: Topology) -> tuple[Protection, ...]:
        """Repairs whose label depth exceeds the PLR's imposition limit (MSD)."""
        return tuple(p for p in self.protections if p.depth > topo.node(p.plr).msd)


def analyze_tilfa(
    topo: Topology,
    mode: str = "link",
    *,
    fib: FibCache | None = None,
    plr: str | None = None,
    destination: str | None = None,
    max_postconv_paths: int = DEFAULT_POSTCONV_PATHS,
) -> CoverageReport:
    """Analyse TI-LFA protection across the whole topology (or a PLR/destination slice)."""
    if mode not in PROTECTION_MODES:
        raise ConstraintError(
            f"unknown protection mode {mode!r}; use {', '.join(PROTECTION_MODES)}"
        )
    cache = fib if fib is not None else FibCache(topo)
    for label, name in (("PLR", plr), ("destination", destination)):
        if name is not None and name not in topo.nodes:
            raise ConstraintError(f"unknown {label} node {name!r}")
    plrs = [plr] if plr else sorted(topo.nodes)
    destinations = [destination] if destination else sorted(topo.nodes)
    results: list[Protection] = []
    for router in plrs:
        for edge in topo.out_edges(router):
            for target in destinations:
                found = compute_protection(
                    topo,
                    cache,
                    router,
                    edge,
                    target,
                    mode,
                    max_postconv_paths=max_postconv_paths,
                )
                if found is not None:
                    results.append(found)
    return CoverageReport(topology=topo.name, mode=mode, protections=tuple(results))


def repair_forwards_safely(topo: Topology, fib: FibCache, protection: Protection) -> bool:
    """Independently validate a repair by replaying it with the *pre-failure* FIBs.

    The PLR imposes the repair list on top of the destination's node SID; every node
    other than the PLR still forwards on its unconverged routing table. The repair is
    safe iff every branch is delivered, nothing touches the failed element and every
    branch has the post-convergence cost.
    """
    if protection.status != STATUS_REPAIR:
        return protection.protected
    edge = topo.edge(protection.protected_edge)
    failure, _ = protection_failure(topo, edge, protection.applied_mode)
    stack = (*protection.repair, node_segment(topo, protection.destination))
    result = simulate_forwarding(topo, protection.plr, stack, fib=fib, down=failure)
    if result.dropped or result.end_nodes != {protection.destination}:
        return False
    return all(cost == protection.backup_cost for cost in result.path_costs(topo))
