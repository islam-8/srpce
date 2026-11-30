"""Tests for bandwidth-aware SR policy placement."""

from __future__ import annotations

import pytest

from helpers import make_topology
from srpce.errors import ConstraintError
from srpce.model import Node, Topology
from srpce.placement import place_demands
from srpce.spf import FibCache
from srpce.traffic import Demand, evaluate_scenario

THREE_ROUTES = [
    ("S", "X", 1, {"bandwidth_mbps": 100}),
    ("X", "T", 1, {"bandwidth_mbps": 100}),
    ("S", "Y", 2, {"bandwidth_mbps": 100}),
    ("Y", "T", 2, {"bandwidth_mbps": 100}),
    ("S", "Z", 3, {"bandwidth_mbps": 100}),
    ("Z", "T", 3, {"bandwidth_mbps": 100}),
]


def parallel_demands(volume: float) -> list[Demand]:
    return [Demand(f"d{i}", "S", "T", volume) for i in (1, 2, 3)]


# ------------------------------------------------------------------ the example network
def test_example_at_sixty_percent(topo, fib, demands):
    result = place_demands(topo, demands, max_util=0.6, fib=fib)
    assert result.baseline.max_utilization == pytest.approx(0.6475)
    assert [e for e, _ in result.baseline.overloaded] == ["p2:eth3", "pe4:eth1"]
    assert list(result.steering) == ["d01"]
    assert len(result.policies) == 1
    (policy,) = result.policies
    assert (policy.name, policy.color, policy.binding_sid) == ("pe1-to-pe2-100", 100, 30000)
    assert (policy.headend, policy.endpoint, policy.bandwidth_mbps) == ("pe1", "pe2", 28000.0)
    assert policy.primary.path.nodes == ("pe1", "p2", "p4", "pe2")  # over the idle chord
    assert policy.primary.labels == [16012, 16014, 16002]
    assert [c.name for c in policy.candidates] == ["primary", "igp-fallback"]
    assert policy.candidates[1].labels == [16002]
    assert result.optimized.max_utilization == pytest.approx(0.55125)
    assert result.optimized.worst_edge == "p4:eth2"
    assert result.optimized.overloaded == ()
    assert result.unresolved == ()
    assert result.improved
    assert result.topology == "carrier-core-8"
    assert result.max_util == 0.6


def test_nothing_to_do_below_the_target(topo, fib, demands):
    result = place_demands(topo, demands, max_util=0.8, fib=fib)
    assert result.policies == ()
    assert result.steering == {}
    assert result.optimized.max_utilization == result.baseline.max_utilization
    assert not result.improved
    assert result.unresolved == ()


def test_placement_is_deterministic(topo, demands):
    first = place_demands(topo, demands, max_util=0.6)
    second = place_demands(topo, demands, max_util=0.6)
    assert [(p.name, p.primary.labels) for p in first.policies] == [
        (p.name, p.primary.labels) for p in second.policies
    ]
    assert first.optimized.loads == second.optimized.loads


@pytest.mark.parametrize("target", [0.2, 0.35, 0.5, 0.6, 0.7, 0.8, 1.0])
def test_placement_never_makes_the_network_worse(topo, demands, target):
    result = place_demands(topo, demands, max_util=target)
    assert result.optimized.max_utilization <= result.baseline.max_utilization + 1e-9
    assert len(result.optimized.overloaded) <= len(result.baseline.overloaded)
    if not result.unresolved:
        assert result.optimized.max_utilization <= target + 1e-9
    assert len(result.policies) <= len(demands)


def test_only_demands_that_cross_overloaded_links_are_steered(topo, fib, demands):
    result = place_demands(topo, demands, max_util=0.5, fib=fib)
    crossing = set()
    for demand in demands:
        crossing |= {demand.name} if evaluate_scenario(topo, fib, [demand]).loads else set()
    assert set(result.steering) < crossing  # strictly fewer demands are steered than exist


# ------------------------------------------------------------ hand-built scenarios
def test_two_demands_are_moved_onto_the_alternative_routes():
    topo = make_topology(THREE_ROUTES)
    result = place_demands(topo, parallel_demands(80.0), max_util=0.9)
    assert result.baseline.max_utilization == pytest.approx(2.4)
    assert [p.name for p in result.policies] == ["S-to-T-100", "S-to-T-101"]
    assert [p.primary.path.nodes for p in result.policies] == [("S", "Y", "T"), ("S", "Z", "T")]
    assert result.steering["d1"].name == "S-to-T-100"
    assert result.steering["d2"].name == "S-to-T-101"
    assert "d3" not in result.steering  # the last demand can stay on the shortest path
    assert [p.primary.labels for p in result.policies] == [
        [topo.label("Y"), topo.label("T")],
        [topo.label("Z"), topo.label("T")],
    ]
    assert result.optimized.max_utilization == pytest.approx(0.8)
    assert result.unresolved == ()
    assert result.optimized.overloaded == ()


def test_demands_too_large_for_any_path_stay_unresolved():
    topo = make_topology(THREE_ROUTES)
    result = place_demands(topo, parallel_demands(95.0), max_util=0.9)
    assert result.policies == ()
    assert result.steering == {}
    # Both hops of the S-X-T route stay overloaded: no path can take another 95 Mbps.
    assert result.unresolved == ("S:eth1", "X:eth2")
    assert not result.improved


def test_partial_relief_is_reported():
    topo = make_topology(THREE_ROUTES)
    demands = [*parallel_demands(80.0), Demand("d4", "S", "T", 80.0)]
    result = place_demands(topo, demands, max_util=0.9)
    assert len(result.policies) == 2  # only two alternative routes exist
    assert result.unresolved == ("S:eth1", "X:eth2")  # two demands remain: 160 > 90 on each hop
    assert result.optimized.max_utilization == pytest.approx(1.6)
    assert result.optimized.max_utilization < result.baseline.max_utilization


def test_metric_choice_selects_the_path_ranking():
    topo = make_topology(
        [
            ("S", "A", 1, {"bandwidth_mbps": 100, "delay_us": 50}),
            ("A", "T", 1, {"bandwidth_mbps": 100, "delay_us": 50}),
            ("S", "B", 5, {"bandwidth_mbps": 100, "delay_us": 1}),
            ("B", "T", 5, {"bandwidth_mbps": 100, "delay_us": 1}),
            ("S", "C", 9, {"bandwidth_mbps": 100, "delay_us": 10}),
            ("C", "T", 9, {"bandwidth_mbps": 100, "delay_us": 10}),
        ]
    )
    demands = [Demand("d1", "S", "T", 80.0), Demand("d2", "S", "T", 80.0)]
    by_igp = place_demands(topo, demands, max_util=0.9, metric="igp")
    by_delay = place_demands(topo, demands, max_util=0.9, metric="delay")
    assert by_igp.policies[0].primary.path.nodes == ("S", "B", "T")
    assert by_delay.policies[0].primary.path.nodes == ("S", "B", "T")
    assert by_delay.policies[0].primary.metric == "delay"
    three = place_demands(
        topo, [*demands, Demand("d3", "S", "T", 80.0)], max_util=0.9, metric="delay"
    )
    assert [p.primary.path.nodes for p in three.policies] == [("S", "B", "T"), ("S", "C", "T")]


# ----------------------------------------------------------------------- validation
@pytest.mark.parametrize("target", [0, -0.1, 1.01, 5])
def test_max_util_validation(topo, demands, target):
    with pytest.raises(ConstraintError, match="max_util"):
        place_demands(topo, demands, max_util=target)


def test_unroutable_demands_are_rejected():
    isolated = Topology(
        "split",
        16000,
        23999,
        [Node("a", "10.0.0.1", 1), Node("b", "10.0.0.2", 2)],
        [],
    )
    with pytest.raises(ConstraintError, match="cannot be routed"):
        place_demands(isolated, [Demand("d", "a", "b", 1.0)])


def test_cache_can_be_shared_or_omitted(topo, demands):
    assert place_demands(topo, demands, max_util=0.6).improved
    assert place_demands(topo, demands, max_util=0.6, fib=FibCache(topo)).improved
