"""Traffic analytics: demand routing, utilisation and failure what-if analysis.

Traffic model
-------------
* Demands are point-to-point rates in Mbps between routers.
* IGP-routed traffic follows hop-by-hop ECMP: at every router the flow towards a
  destination is split *equally across the ECMP next-hop edges* (parallel links count as
  separate next hops).
* A demand steered into an SR policy follows the active candidate path's segment list:
  each node segment is routed with ECMP towards the segment end-point, each adjacency
  segment loads exactly one link.
* After a failure the IGP re-converges (post-convergence FIB). Node segments follow the
  new shortest paths; an adjacency segment over a dead link, or a node segment towards a
  dead node, invalidates that candidate path. The policy then uses its next-best valid
  candidate and finally *falls back to plain IGP routing*, mirroring the behaviour of a
  colored service route whose SR policy went down.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path as FilePath
from typing import Final

import yaml

from .errors import ConstraintError
from .model import Failure, Topology
from .policy import SrPolicy
from .segments import NodeSegment, Segment
from .spf import FibCache, SpfTree
from .topology import NAME_RE

LoadMap = dict[str, float]

LOAD_EPSILON: Final = 1e-9
RANK_DIGITS: Final = 9
SCENARIO_KINDS: Final = ("link", "node", "srlg")
_DEMAND_KEYS = frozenset({"name", "src", "dst", "mbps"})


@dataclass(frozen=True)
class Demand:
    """A point-to-point traffic demand in Mbps."""

    name: str
    src: str
    dst: str
    mbps: float


def load_demands(path: str | FilePath, topo: Topology) -> list[Demand]:
    """Read a traffic matrix from a YAML/JSON file."""
    file = FilePath(path)
    try:
        text = file.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConstraintError(f"cannot read demands file {file}: {exc}") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConstraintError(f"{file}: invalid YAML: {exc}") from exc
    return demands_from_data(data, topo, source=str(file))


def demands_from_data(data: object, topo: Topology, source: str = "<demands>") -> list[Demand]:
    """Validate a parsed demand list (``{"demands": [...]}`` or a bare list)."""
    items = data.get("demands") if isinstance(data, Mapping) else data
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)) or not items:
        raise ConstraintError(f"{source}: 'demands' must be a non-empty list")
    demands: list[Demand] = []
    seen: set[str] = set()
    for position, item in enumerate(items):
        where = f"{source}: demands[{position}]"
        if not isinstance(item, Mapping):
            raise ConstraintError(f"{where} must be a mapping")
        unknown = sorted(set(item) - _DEMAND_KEYS, key=str)
        if unknown:
            raise ConstraintError(f"{where}: unknown key(s) {', '.join(map(str, unknown))}")
        for key in ("name", "src", "dst", "mbps"):
            if key not in item:
                raise ConstraintError(f"{where}: missing required key {key!r}")
        name, src, dst, mbps = item["name"], item["src"], item["dst"], item["mbps"]
        if not isinstance(name, str) or not NAME_RE.match(name):
            raise ConstraintError(f"{where}: name {name!r} must match {NAME_RE.pattern}")
        if name in seen:
            raise ConstraintError(f"{where}: duplicate demand name {name!r}")
        seen.add(name)
        for label, node in (("src", src), ("dst", dst)):
            if not isinstance(node, str) or node not in topo.nodes:
                raise ConstraintError(f"{where}: {label} {node!r} is not a node of the topology")
        if src == dst:
            raise ConstraintError(f"{where}: src and dst must differ")
        if isinstance(mbps, bool) or not isinstance(mbps, (int, float)) or mbps <= 0:
            raise ConstraintError(f"{where}: mbps must be a positive number")
        demands.append(Demand(name=name, src=str(src), dst=str(dst), mbps=float(mbps)))
    return demands


# ------------------------------------------------------------------ flow propagation
def ecmp_loads(tree: SpfTree, destination: str, volume: float) -> LoadMap:
    """Propagate ``volume`` from the tree's source to ``destination`` with equal ECMP splits."""
    dag = tree.dag(destination)
    if not dag:
        return {}
    children: dict[str, list[str]] = defaultdict(list)
    for edge_id in sorted(dag):
        children[dag[edge_id].src].append(edge_id)
    nodes = {tree.source} | {edge.dst for edge in dag.values()}
    inflow: dict[str, float] = defaultdict(float)
    inflow[tree.source] = volume
    loads: LoadMap = defaultdict(float)
    for node in sorted(nodes, key=lambda n: tree.dist[n]):
        amount = inflow[node]
        if node == destination or amount <= 0:
            continue
        outgoing = children[node]
        share = amount / len(outgoing)
        for edge_id in outgoing:
            loads[edge_id] += share
            inflow[dag[edge_id].dst] += share
    return dict(loads)


def route_segments(
    topo: Topology,
    fib: FibCache,
    head_end: str,
    segments: Sequence[Segment],
    volume: float,
    failure: Failure | None = None,
) -> LoadMap | None:
    """Link loads produced by sending ``volume`` along a segment list.

    Returns ``None`` when the segment list is not usable under ``failure``.
    """
    loads: LoadMap = defaultdict(float)
    node = head_end
    for segment in segments:
        if isinstance(segment, NodeSegment):
            if node == segment.node:
                continue
            tree = fib.tree(node, "igp", failure)
            if segment.node not in tree.dist:
                return None
            for edge_id, value in ecmp_loads(tree, segment.node, volume).items():
                loads[edge_id] += value
            node = segment.node
        else:
            edge = topo.edge(segment.edge_id)
            if edge.src != node or (failure is not None and failure.blocks(edge)):
                return None
            loads[edge.id] += volume
            node = edge.dst
    return dict(loads)


@dataclass(frozen=True)
class RouteOutcome:
    """How one demand is carried in a given network state."""

    demand: str
    #: ``igp``, ``policy``, ``fallback`` (policy invalid, IGP used), ``excluded``
    #: (an endpoint failed) or ``unroutable`` (destination unreachable).
    status: str
    loads: LoadMap
    policy: str | None = None
    candidate: str | None = None


def route_demand(
    topo: Topology,
    fib: FibCache,
    demand: Demand,
    failure: Failure | None = None,
    *,
    steering: Mapping[str, SrPolicy] | None = None,
) -> RouteOutcome:
    """Route ``demand`` through the IGP or its steering SR policy under ``failure``."""
    if failure is not None and (demand.src in failure.nodes or demand.dst in failure.nodes):
        return RouteOutcome(demand.name, "excluded", {})
    policy = steering.get(demand.name) if steering is not None else None
    policy_name = policy.name if policy is not None else None
    if policy is not None:
        if policy.headend != demand.src or policy.endpoint != demand.dst:
            raise ConstraintError(
                f"policy {policy.name!r} ({policy.headend}->{policy.endpoint}) cannot steer "
                f"demand {demand.name!r} ({demand.src}->{demand.dst})"
            )
        for candidate in sorted(policy.candidates, key=lambda c: -c.preference):
            loads = route_segments(topo, fib, demand.src, candidate.segments, demand.mbps, failure)
            if loads is not None:
                return RouteOutcome(demand.name, "policy", loads, policy.name, candidate.name)
    tree = fib.tree(demand.src, "igp", failure)
    if demand.dst not in tree.dist:
        return RouteOutcome(demand.name, "unroutable", {}, policy_name)
    status = "fallback" if policy is not None else "igp"
    return RouteOutcome(demand.name, status, ecmp_loads(tree, demand.dst, demand.mbps), policy_name)


def rank_key(value: float, name: str) -> tuple[float, str]:
    """Sort key placing the highest utilisation first.

    Values are rounded before comparison so that floating-point noise (``1.26`` versus
    ``1.2600000000000002``) never decides a tie; ties fall back to the name.
    """
    return (-round(value, RANK_DIGITS), name)


def utilization(topo: Topology, loads: Mapping[str, float]) -> dict[str, float]:
    """Per-edge utilisation (load / capacity); only edges that carry traffic are listed."""
    return {
        edge_id: load / topo.edge(edge_id).bandwidth_mbps
        for edge_id, load in sorted(loads.items())
        if load > LOAD_EPSILON
    }


# -------------------------------------------------------------------- what-if analysis
@dataclass(frozen=True)
class ScenarioResult:
    """Network state for one scenario (the baseline or one failure)."""

    name: str
    kind: str
    loads: LoadMap
    utilization: dict[str, float]
    max_utilization: float
    worst_edge: str | None
    overloaded: tuple[tuple[str, float], ...]
    unroutable: tuple[str, ...]
    excluded: tuple[str, ...]
    fallbacks: tuple[str, ...]

    @property
    def violated(self) -> bool:
        """True when a link exceeds the threshold or a demand cannot be delivered."""
        return bool(self.overloaded or self.unroutable)


def evaluate_scenario(
    topo: Topology,
    fib: FibCache,
    demands: Sequence[Demand],
    failure: Failure | None = None,
    *,
    steering: Mapping[str, SrPolicy] | None = None,
    threshold: float = 0.8,
    name: str = "baseline",
    kind: str = "none",
) -> ScenarioResult:
    """Route every demand under ``failure`` and summarise link utilisation."""
    totals: LoadMap = defaultdict(float)
    unroutable: list[str] = []
    excluded: list[str] = []
    fallbacks: list[str] = []
    for demand in demands:
        outcome = route_demand(topo, fib, demand, failure, steering=steering)
        if outcome.status == "excluded":
            excluded.append(demand.name)
        elif outcome.status == "unroutable":
            unroutable.append(demand.name)
        else:
            if outcome.status == "fallback":
                fallbacks.append(demand.name)
            for edge_id, value in outcome.loads.items():
                totals[edge_id] += value
    util = utilization(topo, totals)
    worst_edge = min(util, key=lambda e: rank_key(util[e], e)) if util else None
    overloaded = tuple(
        sorted(
            (
                (edge_id, value)
                for edge_id, value in util.items()
                if value > threshold + LOAD_EPSILON
            ),
            key=lambda item: rank_key(item[1], item[0]),
        )
    )
    return ScenarioResult(
        name=name,
        kind=kind,
        loads=dict(totals),
        utilization=util,
        max_utilization=util[worst_edge] if worst_edge is not None else 0.0,
        worst_edge=worst_edge,
        overloaded=overloaded,
        unroutable=tuple(unroutable),
        excluded=tuple(excluded),
        fallbacks=tuple(fallbacks),
    )


def failure_scenarios(
    topo: Topology, kinds: Sequence[str] = SCENARIO_KINDS
) -> list[tuple[str, Failure]]:
    """Enumerate single-failure scenarios: every link, every node, every multi-link SRLG."""
    unknown = sorted(set(kinds) - set(SCENARIO_KINDS))
    if unknown:
        raise ConstraintError(
            f"unknown scenario kind(s) {', '.join(unknown)}; use {', '.join(SCENARIO_KINDS)}"
        )
    scenarios: list[tuple[str, Failure]] = []
    for kind in SCENARIO_KINDS:
        if kind not in kinds:
            continue
        if kind == "link":
            scenarios += [("link", topo.failure_link(link_id)) for link_id in sorted(topo.links)]
        elif kind == "node":
            scenarios += [("node", topo.failure_node(node)) for node in sorted(topo.nodes)]
        else:
            scenarios += [
                ("srlg", topo.failure_srlg(srlg))
                for srlg in topo.srlg_ids
                if len(topo.srlg_links(srlg)) >= 2
            ]
    return scenarios


@dataclass(frozen=True)
class WhatIfReport:
    """Baseline plus one result per failure scenario."""

    topology: str
    threshold: float
    baseline: ScenarioResult
    scenarios: tuple[ScenarioResult, ...]

    @property
    def violations(self) -> tuple[ScenarioResult, ...]:
        return tuple(s for s in self.scenarios if s.violated)

    @property
    def worst(self) -> ScenarioResult | None:
        return min(self.scenarios, key=lambda s: rank_key(s.max_utilization, s.name), default=None)


def analyze_failures(
    topo: Topology,
    demands: Sequence[Demand],
    *,
    kinds: Sequence[str] = SCENARIO_KINDS,
    threshold: float = 0.8,
    steering: Mapping[str, SrPolicy] | None = None,
    fib: FibCache | None = None,
) -> WhatIfReport:
    """Evaluate the healthy network and every single-failure scenario."""
    if not 0 < threshold <= 10:
        raise ConstraintError("threshold must be a utilisation ratio in (0, 10], e.g. 0.8")
    cache = fib if fib is not None else FibCache(topo)
    baseline = evaluate_scenario(topo, cache, demands, None, steering=steering, threshold=threshold)
    results = tuple(
        evaluate_scenario(
            topo,
            cache,
            demands,
            failure,
            steering=steering,
            threshold=threshold,
            name=failure.label,
            kind=kind,
        )
        for kind, failure in failure_scenarios(topo, kinds)
    )
    return WhatIfReport(
        topology=topo.name, threshold=threshold, baseline=baseline, scenarios=results
    )
