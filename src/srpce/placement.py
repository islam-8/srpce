"""Bandwidth-aware SR policy placement: relieve overloaded links by steering demands.

Starting from plain IGP routing, the optimiser repeatedly takes the most utilised link
above the target, picks the demand contributing most traffic to it and tries to move
that demand onto the cheapest path whose every link still has room for it (CSPF with a
residual-bandwidth map). Only demands that actually need to move are steered, which keeps
the number of SR policies - a scarce resource on real routers - to a minimum.

This is a deterministic greedy heuristic, not an exact multi-commodity-flow solver: it
never makes a link worse, terminates after at most one move per demand, and reports any
link it could not relieve so an operator can decide between a capacity upgrade and a
manual change.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from .cspf import Constraints, compute_path
from .errors import ConstraintError, NoPathError
from .model import Path, Topology
from .policy import DEFAULT_BSID_BASE, PREF_PRIMARY, SrPolicy, policy_from_paths
from .segments import EncodeMode
from .spf import FibCache
from .traffic import (
    LOAD_EPSILON,
    Demand,
    LoadMap,
    ScenarioResult,
    evaluate_scenario,
    rank_key,
    route_demand,
)

DEFAULT_COLOR_BASE: Final = 100


@dataclass(frozen=True)
class PlacementResult:
    """Outcome of a placement run."""

    topology: str
    max_util: float
    policies: tuple[SrPolicy, ...]
    steering: dict[str, SrPolicy]
    baseline: ScenarioResult
    optimized: ScenarioResult
    unresolved: tuple[str, ...]

    @property
    def improved(self) -> bool:
        return self.optimized.max_utilization < self.baseline.max_utilization - LOAD_EPSILON


def _path_loads(path: Path, volume: float) -> LoadMap:
    return {edge.id: volume for edge in path.edges}


def place_demands(
    topo: Topology,
    demands: Sequence[Demand],
    *,
    max_util: float = 0.8,
    metric: str = "igp",
    color_base: int = DEFAULT_COLOR_BASE,
    bsid_base: int = DEFAULT_BSID_BASE,
    fib: FibCache | None = None,
) -> PlacementResult:
    """Steer as few demands as possible so that no link exceeds ``max_util``."""
    if not 0 < max_util <= 1:
        raise ConstraintError("max_util must be a ratio in (0, 1], e.g. 0.8")
    cache = fib if fib is not None else FibCache(topo)
    by_name = {demand.name: demand for demand in demands}
    contributions: dict[str, LoadMap] = {}
    for demand in demands:
        outcome = route_demand(topo, cache, demand)
        if outcome.status != "igp":
            raise ConstraintError(
                f"demand {demand.name!r} ({demand.src}->{demand.dst}) cannot be routed"
            )
        contributions[demand.name] = outcome.loads

    capacity = {edge_id: edge.bandwidth_mbps * max_util for edge_id, edge in topo.edges.items()}
    loads: LoadMap = defaultdict(float)
    for contribution in contributions.values():
        for edge_id, value in contribution.items():
            loads[edge_id] += value

    steered: dict[str, Path] = {}
    unresolved: set[str] = set()
    # Terminates: every pass either stops or steers one more demand (steered demands are
    # never candidates again), so there are at most ``len(demands) + 1`` passes.
    while True:
        overloaded = sorted(
            (
                (edge_id, load / capacity[edge_id])
                for edge_id, load in loads.items()
                if load > capacity[edge_id] + LOAD_EPSILON and edge_id not in unresolved
            ),
            key=lambda item: rank_key(item[1], item[0]),
        )
        if not overloaded:
            break
        moved = False
        for edge_id, _ in overloaded:
            ranked = sorted(
                (-contribution[edge_id], name)
                for name, contribution in contributions.items()
                if name not in steered and contribution.get(edge_id, 0.0) > LOAD_EPSILON
            )
            for _, name in ranked:
                demand = by_name[name]
                remainder = {
                    eid: loads.get(eid, 0.0) - contributions[name].get(eid, 0.0) for eid in capacity
                }
                headroom = {eid: capacity[eid] - remainder[eid] for eid in capacity}
                try:
                    path = compute_path(
                        topo,
                        demand.src,
                        demand.dst,
                        Constraints(metric=metric, bandwidth_mbps=demand.mbps),
                        available_bw=headroom,
                    )
                except NoPathError:
                    continue
                new_contribution = _path_loads(path, demand.mbps)
                for eid in capacity:
                    loads[eid] = remainder[eid] + new_contribution.get(eid, 0.0)
                contributions[name] = new_contribution
                steered[name] = path
                moved = True
                break
            if moved:
                break
            unresolved.add(edge_id)
        if not moved:
            break
        unresolved.clear()

    policies: list[SrPolicy] = []
    steering: dict[str, SrPolicy] = {}
    reserved = {edge_id: float(edge.bandwidth_mbps) for edge_id, edge in topo.edges.items()}
    for index, name in enumerate(sorted(steered)):
        demand = by_name[name]
        path = steered[name]
        policy = policy_from_paths(
            topo,
            cache,
            name=f"{demand.src}-to-{demand.dst}-{color_base + index}",
            headend=demand.src,
            endpoint=demand.dst,
            color=color_base + index,
            binding_sid=bsid_base + index,
            bandwidth_mbps=demand.mbps,
            constraints=Constraints(metric=metric, bandwidth_mbps=demand.mbps),
            available=reserved,
            paths=[("primary", PREF_PRIMARY, path)],
            mode=EncodeMode.EXACT,
            fallback_igp=True,
        )
        policies.append(policy)
        steering[name] = policy

    baseline = evaluate_scenario(topo, cache, demands, None, threshold=max_util)
    optimized = evaluate_scenario(
        topo, cache, demands, None, steering=steering, threshold=max_util, name="optimized"
    )
    still_over = tuple(edge_id for edge_id, _ in optimized.overloaded)
    return PlacementResult(
        topology=topo.name,
        max_util=max_util,
        policies=tuple(policies),
        steering=steering,
        baseline=baseline,
        optimized=optimized,
        unresolved=still_over,
    )
