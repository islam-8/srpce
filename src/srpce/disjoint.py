"""Optimal disjoint path pairs (link-, node- and SRLG-disjoint).

The naive approach, "take the shortest path, delete it, find another", fails on *trap
topologies* where the shortest path blocks every disjoint alternative even though a
disjoint pair exists. This module instead enumerates candidate primaries in ascending
cost order (Yen) and, for each, computes the best secondary in the graph with the
primary's shared-risk elements removed.

Correctness of the early stop: let ``{A, B}`` be an optimal pair with
``cost(A) <= cost(B)``. Then ``A`` is enumerated as a primary, and its best secondary
costs at most ``cost(B)``. Any primary ``P`` with ``2 * cost(P) >= best_total`` can only
be the cheaper member of a pair whose total is ``>= 2 * cost(P) >= best_total``, so the
search can stop. The result is therefore exactly optimal whenever the stop condition is
reached (``optimal=True``); if the candidate cap is hit first the best pair found so far
is returned with ``optimal=False``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from .cspf import (
    DEFAULT_K_LIMIT,
    Constraints,
    best_path,
    k_shortest_paths,
    make_edge_filter,
    path_satisfies,
    validate_request,
)
from .errors import ConstraintError, NoPathError
from .model import Failure, Path, Topology

DISJOINT_MODES: Final = ("link", "node", "srlg")
DEFAULT_MAX_CANDIDATES: Final = 64


@dataclass(frozen=True)
class DisjointPair:
    """Two paths between the same endpoints that share no risk element."""

    primary: Path
    secondary: Path
    mode: str
    metric: str
    optimal: bool
    candidates_examined: int

    @property
    def total_cost(self) -> int:
        return self.primary.cost(self.metric) + self.secondary.cost(self.metric)


def shared_risk_failure(topo: Topology, path: Path, mode: str) -> Failure:
    """Elements a path disjoint from ``path`` must avoid, as a :class:`Failure`."""
    if mode not in DISJOINT_MODES:
        raise ConstraintError(
            f"unknown disjointness mode {mode!r}; use {', '.join(DISJOINT_MODES)}"
        )
    links = set(path.link_ids)
    nodes: set[str] = set()
    if mode == "node":
        nodes.update(path.nodes[1:-1])
    elif mode == "srlg":
        for srlg in path.srlgs:
            links |= topo.srlg_links(srlg)
    return Failure(links=frozenset(links), nodes=frozenset(nodes))


def are_disjoint(first: Path, second: Path, mode: str) -> bool:
    """True when ``first`` and ``second`` are disjoint under ``mode``."""
    if mode not in DISJOINT_MODES:
        raise ConstraintError(
            f"unknown disjointness mode {mode!r}; use {', '.join(DISJOINT_MODES)}"
        )
    if first.link_ids & second.link_ids:
        return False
    if mode == "node":
        return not (set(first.nodes[1:-1]) & set(second.nodes[1:-1]))
    if mode == "srlg":
        return not (first.srlgs & second.srlgs)
    return True


def cheaper_first(first: Path, second: Path, metric: str) -> tuple[Path, Path]:
    """Order two paths by ``(cost, edge ids)`` so the cheaper one comes first."""
    if (second.cost(metric), second.edge_ids) < (first.cost(metric), first.edge_ids):
        return second, first
    return first, second


def compute_disjoint_pair(
    topo: Topology,
    src: str,
    dst: str,
    mode: str = "link",
    constraints: Constraints | None = None,
    *,
    available_bw: Mapping[str, float] | None = None,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    k_limit: int = DEFAULT_K_LIMIT,
) -> DisjointPair:
    """Return the minimum-total-cost disjoint pair honouring ``constraints``.

    Both paths of the pair must satisfy the same constraints. The returned ``primary``
    is the cheaper of the two.

    Raises:
        ConstraintError: malformed request (unknown mode, ``via`` waypoints, ...).
        NoPathError: the topology admits no such pair under the constraints.
    """
    if mode not in DISJOINT_MODES:
        raise ConstraintError(
            f"unknown disjointness mode {mode!r}; use {', '.join(DISJOINT_MODES)}"
        )
    c = constraints if constraints is not None else Constraints()
    validate_request(topo, src, dst, c)
    if c.via:
        raise ConstraintError("'via' waypoints cannot be combined with disjoint path pairs")
    edge_filter = make_edge_filter(c, available_bw)
    metric = c.metric

    best: tuple[int, int, tuple[str, ...], Path, Path] | None = None
    examined = 0
    proven = True
    for primary in k_shortest_paths(topo, src, dst, metric, edge_filter=edge_filter):
        cost = primary.cost(metric)
        if best is not None and 2 * cost >= best[0]:
            break
        if c.max_cost is not None and cost > c.max_cost:
            break
        if metric == "delay" and c.max_delay_us is not None and cost > c.max_delay_us:
            break
        if examined >= max_candidates:
            proven = False
            break
        examined += 1
        if not path_satisfies(primary, c):
            continue
        secondary = best_path(
            topo,
            src,
            dst,
            c,
            edge_filter,
            failure=shared_risk_failure(topo, primary, mode),
            k_limit=k_limit,
        )
        if secondary is None:
            continue
        total = cost + secondary.cost(metric)
        candidate = (total, cost, primary.edge_ids, primary, secondary)
        if best is None or candidate[:3] < best[:3]:
            best = candidate

    if best is None:
        raise NoPathError(f"no {mode}-disjoint path pair {src} <-> {dst} satisfies: {c.describe()}")
    first, second = cheaper_first(best[3], best[4], metric)
    return DisjointPair(
        primary=first,
        secondary=second,
        mode=mode,
        metric=metric,
        optimal=proven,
        candidates_examined=examined,
    )
