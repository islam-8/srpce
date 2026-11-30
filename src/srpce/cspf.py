"""Constraint-based shortest path first (CSPF) and K-shortest-path enumeration.

Edge-level constraints (bandwidth, affinities, SRLG/link/node exclusion) are applied by
pruning the graph before running SPF. Path-level constraints (hop count, delay budget,
cost bound) are not decomposable per edge, so they are enforced by walking the paths in
ascending cost order with Yen's algorithm and returning the first one that satisfies
them.
"""

from __future__ import annotations

import heapq
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Any, Final

from .errors import ConstraintError, NoPathError
from .model import METRIC_KINDS, Edge, Failure, Path, Topology
from .spf import EdgeFilter, spf

DEFAULT_K_LIMIT: Final = 64
BANDWIDTH_EPSILON: Final = 1e-6

_CONSTRAINT_KEYS = frozenset(
    {
        "metric",
        "bandwidth_mbps",
        "include_any",
        "include_all",
        "exclude_any",
        "exclude_nodes",
        "exclude_links",
        "exclude_srlgs",
        "via",
        "max_hops",
        "max_delay_us",
        "max_cost",
    }
)


def _string_list(value: object, key: str) -> list[str]:
    if isinstance(value, str) or not isinstance(value, (list, tuple, set, frozenset)):
        raise ConstraintError(f"constraint {key!r} must be a list of strings")
    items = list(value)
    if not all(isinstance(item, str) for item in items):
        raise ConstraintError(f"constraint {key!r} must be a list of strings")
    return [str(item) for item in items]


def _optional_positive_int(data: Mapping[str, Any], key: str) -> int | None:
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConstraintError(f"constraint {key!r} must be a positive integer, got {value!r}")
    return int(value)


@dataclass(frozen=True)
class Constraints:
    """Requirements a path must satisfy.

    Affinity semantics follow RFC 3209 / RFC 7308 style admin-group filtering:

    * ``exclude_any``: reject a link that carries *any* listed affinity;
    * ``include_any``: accept only links that carry *at least one* listed affinity;
    * ``include_all``: accept only links that carry *all* listed affinities.
    """

    metric: str = "igp"
    bandwidth_mbps: float = 0.0
    include_any: frozenset[str] = frozenset()
    include_all: frozenset[str] = frozenset()
    exclude_any: frozenset[str] = frozenset()
    exclude_nodes: frozenset[str] = frozenset()
    exclude_links: frozenset[str] = frozenset()
    exclude_srlgs: frozenset[int] = frozenset()
    via: tuple[str, ...] = ()
    max_hops: int | None = None
    max_delay_us: int | None = None
    max_cost: int | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> Constraints:
        """Build constraints from a parsed YAML/JSON mapping, rejecting unknown keys."""
        if not data:
            return cls()
        unknown = sorted(set(data) - _CONSTRAINT_KEYS)
        if unknown:
            raise ConstraintError(
                f"unknown constraint(s) {', '.join(unknown)}; "
                f"allowed: {', '.join(sorted(_CONSTRAINT_KEYS))}"
            )
        kwargs: dict[str, Any] = {}
        if "metric" in data:
            kwargs["metric"] = str(data["metric"])
        if "bandwidth_mbps" in data:
            bandwidth = data["bandwidth_mbps"]
            if isinstance(bandwidth, bool) or not isinstance(bandwidth, (int, float)):
                raise ConstraintError("constraint 'bandwidth_mbps' must be a number")
            kwargs["bandwidth_mbps"] = float(bandwidth)
        for key in ("include_any", "include_all", "exclude_any", "exclude_nodes", "exclude_links"):
            if key in data:
                kwargs[key] = frozenset(_string_list(data[key], key))
        if "exclude_srlgs" in data:
            raw = data["exclude_srlgs"]
            if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple, set, frozenset)):
                raise ConstraintError("constraint 'exclude_srlgs' must be a list of integers")
            values = list(raw)
            if not all(isinstance(v, int) and not isinstance(v, bool) for v in values):
                raise ConstraintError("constraint 'exclude_srlgs' must be a list of integers")
            kwargs["exclude_srlgs"] = frozenset(int(v) for v in values)
        if "via" in data:
            kwargs["via"] = tuple(_string_list(data["via"], "via"))
        for key in ("max_hops", "max_delay_us", "max_cost"):
            kwargs[key] = _optional_positive_int(data, key)
        return cls(**kwargs)

    def with_bandwidth(self, bandwidth_mbps: float) -> Constraints:
        return replace(self, bandwidth_mbps=bandwidth_mbps)

    @property
    def has_path_level_limits(self) -> bool:
        return (
            self.max_hops is not None or self.max_delay_us is not None or self.max_cost is not None
        )

    def validate(self, topo: Topology) -> None:
        """Check every reference against ``topo``; raise :class:`ConstraintError` on mistakes."""
        if self.metric not in METRIC_KINDS:
            raise ConstraintError(
                f"unknown metric {self.metric!r}; expected one of {', '.join(METRIC_KINDS)}"
            )
        if self.bandwidth_mbps < 0:
            raise ConstraintError("bandwidth_mbps must be >= 0")
        for name in (*self.via, *self.exclude_nodes):
            if name not in topo.nodes:
                raise ConstraintError(f"unknown node {name!r} in constraints")
        for link_id in self.exclude_links:
            if link_id not in topo.links:
                raise ConstraintError(f"unknown link {link_id!r} in constraints")
        known = set(topo.affinity_names)
        for tag in (*self.include_any, *self.include_all, *self.exclude_any):
            if tag not in known:
                raise ConstraintError(
                    f"unknown affinity {tag!r}; topology defines: {', '.join(sorted(known)) or '-'}"
                )
        for srlg in self.exclude_srlgs:
            if not topo.srlg_links(srlg):
                raise ConstraintError(f"unknown SRLG {srlg}")
        if len(set(self.via)) != len(self.via):
            raise ConstraintError("'via' must not repeat a node")
        overlap = set(self.via) & set(self.exclude_nodes)
        if overlap:
            raise ConstraintError(f"nodes {sorted(overlap)} are both required and excluded")

    def describe(self) -> str:
        """Compact human-readable description (used in error messages and reports)."""
        parts = [f"metric={self.metric}"]
        if self.bandwidth_mbps:
            parts.append(f"bandwidth>={self.bandwidth_mbps:g}Mbps")
        for label, values in (
            ("include-any", self.include_any),
            ("include-all", self.include_all),
            ("exclude-any", self.exclude_any),
            ("exclude-nodes", self.exclude_nodes),
            ("exclude-links", self.exclude_links),
        ):
            if values:
                parts.append(f"{label}={','.join(sorted(values))}")
        if self.exclude_srlgs:
            parts.append(f"exclude-srlgs={','.join(str(s) for s in sorted(self.exclude_srlgs))}")
        if self.via:
            parts.append(f"via={','.join(self.via)}")
        if self.max_hops is not None:
            parts.append(f"max-hops={self.max_hops}")
        if self.max_delay_us is not None:
            parts.append(f"max-delay={self.max_delay_us}us")
        if self.max_cost is not None:
            parts.append(f"max-cost={self.max_cost}")
        return " ".join(parts)


def make_edge_filter(
    constraints: Constraints, available_bw: Mapping[str, float] | None = None
) -> EdgeFilter:
    """Return a predicate that is true for edges allowed by the edge-level constraints.

    ``available_bw`` maps edge id -> bandwidth (Mbps) that may still be reserved; edges
    missing from the mapping are assumed to offer their full capacity.
    """
    c = constraints

    def allowed(edge: Edge) -> bool:
        if edge.src in c.exclude_nodes or edge.dst in c.exclude_nodes:
            return False
        if edge.link_id in c.exclude_links:
            return False
        if c.exclude_srlgs and not c.exclude_srlgs.isdisjoint(edge.srlgs):
            return False
        if c.exclude_any and not c.exclude_any.isdisjoint(edge.affinity):
            return False
        if c.include_any and c.include_any.isdisjoint(edge.affinity):
            return False
        if c.include_all and not c.include_all <= edge.affinity:
            return False
        if c.bandwidth_mbps > 0:
            free = (
                edge.bandwidth_mbps
                if available_bw is None
                else available_bw.get(edge.id, edge.bandwidth_mbps)
            )
            if free + BANDWIDTH_EPSILON < c.bandwidth_mbps:
                return False
        return True

    return allowed


def path_satisfies(path: Path, constraints: Constraints) -> bool:
    """Check the path-level limits (hops, delay budget, cost bound)."""
    c = constraints
    if c.max_hops is not None and path.hops > c.max_hops:
        return False
    if c.max_delay_us is not None and path.delay_us > c.max_delay_us:
        return False
    return not (c.max_cost is not None and path.cost(c.metric) > c.max_cost)


def _shortest(
    topo: Topology,
    src: str,
    dst: str,
    metric: str,
    *,
    failure: Failure | None,
    blocked_edges: frozenset[str],
    blocked_nodes: frozenset[str],
    edge_filter: EdgeFilter | None,
) -> Path | None:
    tree = spf(
        topo,
        src,
        metric,
        failure=failure,
        blocked_edges=blocked_edges,
        blocked_nodes=blocked_nodes,
        edge_filter=edge_filter,
    )
    edges = tree.shortest_path(dst)
    return Path(edges) if edges is not None else None


def k_shortest_paths(
    topo: Topology,
    src: str,
    dst: str,
    metric: str = "igp",
    *,
    edge_filter: EdgeFilter | None = None,
    failure: Failure | None = None,
) -> Iterator[Path]:
    """Yield loop-free paths ``src -> dst`` in non-decreasing cost (Yen's algorithm).

    The generator is lazy: the first path costs one SPF run and further paths are only
    computed when requested. Paths are edge sequences, so parallel links yield distinct
    paths. Ties are broken deterministically by edge-id order.
    """
    first = _shortest(
        topo,
        src,
        dst,
        metric,
        failure=failure,
        blocked_edges=frozenset(),
        blocked_nodes=frozenset(),
        edge_filter=edge_filter,
    )
    if first is None:
        return
    accepted: list[Path] = [first]
    seen: set[tuple[str, ...]] = {first.edge_ids}
    candidates: list[tuple[int, tuple[str, ...], Path]] = []
    yield first
    while True:
        previous = accepted[-1]
        for index in range(len(previous.edges)):
            spur_node = previous.edges[index].src
            root = previous.edges[:index]
            root_ids = tuple(edge.id for edge in root)
            blocked_edges = {
                other.edges[index].id
                for other in accepted
                if len(other.edges) > index and other.edge_ids[:index] == root_ids
            }
            blocked_nodes = frozenset(edge.src for edge in root)
            spur = _shortest(
                topo,
                spur_node,
                dst,
                metric,
                failure=failure,
                blocked_edges=frozenset(blocked_edges),
                blocked_nodes=blocked_nodes,
                edge_filter=edge_filter,
            )
            if spur is None:
                continue
            total = Path((*root, *spur.edges))
            if total.edge_ids in seen:
                continue
            seen.add(total.edge_ids)
            heapq.heappush(candidates, (total.cost(metric), total.edge_ids, total))
        if not candidates:
            return
        chosen = heapq.heappop(candidates)[2]
        accepted.append(chosen)
        yield chosen


def best_path(
    topo: Topology,
    src: str,
    dst: str,
    constraints: Constraints,
    edge_filter: EdgeFilter,
    *,
    failure: Failure | None = None,
    k_limit: int = DEFAULT_K_LIMIT,
) -> Path | None:
    """Cheapest path honouring edge- *and* path-level constraints, or ``None``.

    Candidates are examined in ascending cost order. Enumeration stops early once the
    cost alone already violates a bound, or after ``k_limit`` candidates.
    """
    c = constraints
    candidates = k_shortest_paths(
        topo, src, dst, c.metric, edge_filter=edge_filter, failure=failure
    )
    for explored, path in enumerate(candidates, start=1):
        cost = path.cost(c.metric)
        if c.max_cost is not None and cost > c.max_cost:
            return None
        if c.metric == "delay" and c.max_delay_us is not None and cost > c.max_delay_us:
            return None
        if path_satisfies(path, c):
            return path
        if explored >= k_limit:
            return None
    return None


def _path_via(
    topo: Topology, src: str, dst: str, constraints: Constraints, edge_filter: EdgeFilter
) -> Path | None:
    """Chain shortest legs through the ordered waypoints, keeping the result loop-free."""
    waypoints = [src, *constraints.via, dst]
    used: set[str] = set()
    edges: list[Edge] = []
    for index in range(len(waypoints) - 1):
        leg_src, leg_dst = waypoints[index], waypoints[index + 1]
        future = frozenset(waypoints[index + 2 :])
        blocked = frozenset((used - {leg_src}) | future)
        tree = spf(
            topo,
            leg_src,
            constraints.metric,
            blocked_nodes=blocked,
            edge_filter=edge_filter,
        )
        leg = tree.shortest_path(leg_dst)
        if leg is None:
            return None
        edges.extend(leg)
        used.add(leg_src)
        used.update(edge.dst for edge in leg)
    path = Path(tuple(edges))
    return path if path_satisfies(path, constraints) else None


def validate_request(topo: Topology, src: str, dst: str, constraints: Constraints) -> None:
    """Validate endpoints and constraints for a path request."""
    for name in (src, dst):
        if name not in topo.nodes:
            raise ConstraintError(f"unknown node {name!r}")
    if src == dst:
        raise ConstraintError("source and destination must be different nodes")
    constraints.validate(topo)
    if src in constraints.exclude_nodes or dst in constraints.exclude_nodes:
        raise ConstraintError("the source or destination node is listed in exclude_nodes")


def compute_path(
    topo: Topology,
    src: str,
    dst: str,
    constraints: Constraints | None = None,
    *,
    available_bw: Mapping[str, float] | None = None,
    k_limit: int = DEFAULT_K_LIMIT,
) -> Path:
    """Compute the best constrained path from ``src`` to ``dst``.

    Raises:
        ConstraintError: the request is malformed.
        NoPathError: no path satisfies all constraints.
    """
    c = constraints if constraints is not None else Constraints()
    validate_request(topo, src, dst, c)
    edge_filter = make_edge_filter(c, available_bw)
    if c.via:
        found = _path_via(topo, src, dst, c, edge_filter)
    else:
        found = best_path(topo, src, dst, c, edge_filter, k_limit=k_limit)
    if found is None:
        bound = (
            f" (examined at most {k_limit} candidate paths)"
            if c.has_path_level_limits and not c.via
            else ""
        )
        raise NoPathError(f"no path {src} -> {dst} satisfies: {c.describe()}{bound}")
    return found
