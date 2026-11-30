"""Tests for demand routing, utilisation and failure what-if analysis."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

import pytest

from helpers import make_topology, random_topology
from srpce.errors import ConstraintError
from srpce.model import Failure
from srpce.placement import place_demands
from srpce.policy import compute_policies, intents_from_data
from srpce.segments import adj_segment, node_segment
from srpce.spf import FibCache
from srpce.traffic import (
    SCENARIO_KINDS,
    Demand,
    analyze_failures,
    demands_from_data,
    ecmp_loads,
    evaluate_scenario,
    failure_scenarios,
    load_demands,
    rank_key,
    route_demand,
    route_segments,
    utilization,
)


def policy_for(topo, **fields):
    entry = {"name": "P", "headend": "pe1", "endpoint": "pe3", "color": 1}
    entry.update(fields)
    return compute_policies(topo, intents_from_data([entry]))[0]


# ------------------------------------------------------------------- demand parsing
def test_example_demands(demands):
    assert len(demands) == 12
    assert demands[0] == Demand(name="d01", src="pe1", dst="pe2", mbps=28000.0)
    assert sum(d.mbps for d in demands) == pytest.approx(115500.0)


def valid(**overrides):
    entry = {"name": "d", "src": "pe1", "dst": "pe2", "mbps": 10}
    entry.update(overrides)
    return entry


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ({"demands": []}, "non-empty list"),
        ({}, "non-empty list"),
        ("text", "non-empty list"),
        ([5], "must be a mapping"),
        ([valid(colour=1)], "unknown key"),
        ([{"name": "d", "src": "pe1", "dst": "pe2"}], "missing required key 'mbps'"),
        ([valid(name="1bad")], "must match"),
        ([valid(), valid()], "duplicate demand name"),
        ([valid(src="ghost")], "src 'ghost' is not a node"),
        ([valid(dst=5)], "dst 5 is not a node"),
        ([valid(dst="pe1")], "src and dst must differ"),
        ([valid(mbps=0)], "positive number"),
        ([valid(mbps=-3)], "positive number"),
        ([valid(mbps=True)], "positive number"),
        ([valid(mbps="10")], "positive number"),
    ],
)
def test_demand_validation(topo, document, message):
    with pytest.raises(ConstraintError, match=message):
        demands_from_data(document, topo)


def test_load_demands_file_errors(topo, tmp_path: Path):
    with pytest.raises(ConstraintError, match="cannot read demands file"):
        load_demands(tmp_path / "missing.yaml", topo)
    broken = tmp_path / "broken.yaml"
    broken.write_text("demands: [unclosed", encoding="utf-8")
    with pytest.raises(ConstraintError, match="invalid YAML"):
        load_demands(broken, topo)
    bare = tmp_path / "bare.yaml"
    bare.write_text("- {name: d, src: pe1, dst: pe2, mbps: 5}\n", encoding="utf-8")
    assert load_demands(bare, topo)[0].mbps == 5.0


# ----------------------------------------------------------------- flow propagation
def test_ecmp_split_on_the_two_planes(topo, fib):
    loads = ecmp_loads(fib.tree("pe1"), "pe2", 40000.0)
    assert sorted(loads) == sorted(
        ["pe1:eth1", "p1:eth3", "pe4:eth1", "p4:eth4", "pe1:eth2", "p2:eth3", "pe3:eth2", "p3:eth3"]
    )
    assert all(value == pytest.approx(20000.0) for value in loads.values())
    assert ecmp_loads(fib.tree("pe1"), "pe1", 5.0) == {}


def test_parallel_links_split_traffic_equally():
    topo = make_topology([("a", "b", 5), ("a", "b", 5), ("b", "c", 1)])
    loads = ecmp_loads(FibCache(topo).tree("a"), "c", 90.0)
    assert loads == {"a:eth1": 45.0, "a:eth2": 45.0, "b:eth3": 90.0}


def test_rank_key_ignores_float_noise_and_orders_by_name():
    assert rank_key(1.26, "x") == rank_key(1.2600000000000002, "x")
    assert sorted([rank_key(0.5, "b"), rank_key(0.9, "z"), rank_key(0.5, "a")]) == [
        rank_key(0.9, "z"),
        rank_key(0.5, "a"),
        rank_key(0.5, "b"),
    ]


@pytest.mark.parametrize("seed", range(25))
def test_ecmp_loads_conserve_flow_and_split_equally(seed):
    topo = random_topology(seed, nodes=7, extra=5, parallel=seed % 2 == 0)
    fib = FibCache(topo)
    names = sorted(topo.nodes)
    src, dst = names[0], names[-1]
    tree = fib.tree(src)
    loads = ecmp_loads(tree, dst, 100.0)
    inflow: dict[str, float] = defaultdict(float)
    outflow: dict[str, float] = defaultdict(float)
    by_node: dict[str, list[float]] = defaultdict(list)
    for edge_id, value in loads.items():
        edge = topo.edge(edge_id)
        outflow[edge.src] += value
        inflow[edge.dst] += value
        by_node[edge.src].append(value)
    assert outflow[src] == pytest.approx(100.0)
    assert inflow[src] == 0
    assert inflow[dst] == pytest.approx(100.0)
    assert outflow[dst] == 0
    for node in names:
        if node not in (src, dst):
            assert inflow[node] == pytest.approx(outflow[node])
    for values in by_node.values():  # equal split across a node's ECMP next hops
        assert max(values) == pytest.approx(min(values))
    assert set(loads) <= set(tree.dag(dst))


# ---------------------------------------------------------------- segment routing
def test_route_segments_follows_the_segment_list(topo, fib):
    loads = route_segments(
        topo, fib, "pe1", [node_segment(topo, "p4"), node_segment(topo, "pe2")], 10.0
    )
    assert loads == {"pe1:eth1": 10.0, "p1:eth3": 10.0, "pe4:eth1": 10.0, "p4:eth4": 10.0}
    adjacency = adj_segment(topo, topo.edge("pe1:eth3"))
    loads = route_segments(topo, fib, "pe1", [adjacency, node_segment(topo, "pe3")], 7.0)
    assert loads == {"pe1:eth3": 7.0, "p2:eth3": 7.0}


def test_route_segments_invalid_cases(topo, fib):
    adjacency = adj_segment(topo, topo.edge("pe1:eth3"))
    assert route_segments(topo, fib, "p1", [adjacency], 1.0) is None  # wrong node
    assert route_segments(topo, fib, "pe1", [adjacency], 1.0, topo.failure_link("L12")) is None
    dead_node = Failure(nodes=frozenset({"pe2"}))
    assert route_segments(topo, fib, "pe1", [node_segment(topo, "pe2")], 1.0, dead_node) is None
    assert route_segments(topo, fib, "pe1", [node_segment(topo, "pe1")], 1.0) == {}


# -------------------------------------------------------------------- route_demand
def test_route_demand_statuses(topo, fib):
    demand = Demand("d", "pe1", "pe3", 1000.0)
    plain = route_demand(topo, fib, demand)
    assert plain.status == "igp"
    assert plain.policy is None
    assert plain.loads == {"pe1:eth2": 1000.0, "p2:eth3": 1000.0}

    policy = policy_for(topo, constraints={"exclude_links": ["L02"]})
    steered = route_demand(topo, fib, demand, steering={"d": policy})
    assert steered.status == "policy"
    assert steered.candidate == "primary"
    assert steered.loads == {"pe1:eth3": 1000.0, "p2:eth3": 1000.0}  # over the parallel circuit

    # The adjacency segment dies with L12 and the policy has no other candidate: IGP fallback.
    fallback = route_demand(topo, fib, demand, topo.failure_link("L12"), steering={"d": policy})
    assert fallback.status == "fallback"
    assert fallback.policy == "P"
    assert fallback.loads == plain.loads

    excluded = route_demand(topo, fib, demand, topo.failure_node("pe3"))
    assert excluded.status == "excluded"
    assert excluded.loads == {}


def test_node_segments_survive_a_link_failure_but_follow_the_new_igp_path(topo, fib):
    policy = policy_for(
        topo, endpoint="pe2", constraints={"metric": "delay"}, name="LOW", color=2
    )  # [p2, p4, pe2] over the chord
    demand = Demand("d", "pe1", "pe2", 100.0)
    healthy = route_demand(topo, fib, demand, steering={"d": policy})
    assert healthy.loads == {"pe1:eth2": 100.0, "p2:eth4": 100.0, "p4:eth4": 100.0}
    after = route_demand(topo, fib, demand, topo.failure_link("L09"), steering={"d": policy})
    assert after.status == "policy"
    assert after.candidate == "primary"
    # The p2 -> p4 node segment now has two equal-cost IGP paths (via pe3/p3 and via p1/pe4).
    assert after.loads == {
        "pe1:eth2": 100.0,
        "p2:eth3": 50.0,
        "pe3:eth2": 50.0,
        "p3:eth2": 50.0,
        "p2:eth2": 50.0,
        "p1:eth3": 50.0,
        "pe4:eth1": 50.0,
        "p4:eth4": 100.0,
    }


def test_backup_candidate_takes_over_when_the_primary_dies(topo, fib):
    policy = policy_for(
        topo,
        endpoint="pe2",
        constraints={"metric": "delay", "max_delay_us": 7000},
        disjoint="srlg",
        name="LOW",
        color=2,
    )
    demand = Demand("d", "pe1", "pe2", 100.0)
    outcome = route_demand(topo, fib, demand, topo.failure_node("p2"), steering={"d": policy})
    assert outcome.status == "policy"
    assert outcome.candidate == "backup"


def test_unroutable_demand_when_partitioned():
    topo = make_topology([("a", "b", 1), ("b", "c", 1)])
    fib = FibCache(topo)
    outcome = route_demand(topo, fib, Demand("d", "a", "c", 5.0), topo.failure_link("b-c"))
    assert outcome.status == "unroutable"
    assert outcome.loads == {}


def test_policy_must_match_the_demand(topo, fib):
    policy = policy_for(topo)
    with pytest.raises(ConstraintError, match="cannot steer demand"):
        route_demand(topo, fib, Demand("d", "pe1", "pe2", 1.0), steering={"d": policy})


# ------------------------------------------------------------------ what-if analysis
def test_utilization_skips_idle_edges(topo):
    util = utilization(topo, {"p2:eth3": 20000.0, "pe1:eth1": 0.0})
    assert util == {"p2:eth3": 0.5}


def test_baseline_scenario(topo, fib, demands):
    result = evaluate_scenario(topo, fib, demands)
    assert (result.name, result.kind) == ("baseline", "none")
    assert result.max_utilization == pytest.approx(0.6475)
    assert result.worst_edge == "p2:eth3"
    assert result.overloaded == ()
    assert not result.violated
    assert result.excluded == result.unroutable == result.fallbacks == ()
    tight = evaluate_scenario(topo, fib, demands, threshold=0.6)
    assert [edge for edge, _ in tight.overloaded] == ["p2:eth3", "pe4:eth1"]
    assert tight.violated
    assert sum(result.loads.values()) > sum(d.mbps for d in demands)  # multi-hop traffic


def test_scenarios_count_policy_fallbacks(topo, fib):
    policy = policy_for(topo, constraints={"exclude_links": ["L02"]})  # adjacency SID of L12
    demand = Demand("d", "pe1", "pe3", 1000.0)
    healthy = evaluate_scenario(topo, fib, [demand], steering={"d": policy})
    assert healthy.fallbacks == ()
    assert healthy.loads["pe1:eth3"] == 1000.0
    broken = evaluate_scenario(
        topo,
        fib,
        [demand],
        topo.failure_link("L12"),
        steering={"d": policy},
        name="link:L12",
        kind="link",
    )
    assert broken.fallbacks == ("d",)
    assert (broken.name, broken.kind) == ("link:L12", "link")
    assert broken.loads == {"pe1:eth2": 1000.0, "p2:eth3": 1000.0}  # plain IGP path


def test_scenario_enumeration(topo):
    assert SCENARIO_KINDS == ("link", "node", "srlg")
    scenarios = failure_scenarios(topo)
    assert [kind for kind, _ in scenarios].count("link") == 12
    assert [kind for kind, _ in scenarios].count("node") == 8
    assert [f.label for kind, f in scenarios if kind == "srlg"] == ["srlg:10", "srlg:20"]
    assert len(failure_scenarios(topo, ["node"])) == 8
    assert failure_scenarios(topo, []) == []
    with pytest.raises(ConstraintError, match="unknown scenario kind"):
        failure_scenarios(topo, ["fibre"])


def test_single_link_srlgs_are_not_duplicated_as_scenarios():
    topo = make_topology(
        [("a", "b", 1, {"srlg": [1]}), ("b", "c", 1, {"srlg": [2]}), ("a", "c", 1, {"srlg": [2]})]
    )
    assert [f.label for _, f in failure_scenarios(topo, ["srlg"])] == ["srlg:2"]


def test_example_what_if_results_are_pinned(topo, fib, demands):
    report = analyze_failures(topo, demands, fib=fib)
    assert len(report.scenarios) == 22
    assert len(report.violations) == 15
    assert report.baseline.max_utilization == pytest.approx(0.6475)
    assert len(analyze_failures(topo, demands, threshold=1.0, fib=fib).violations) == 4
    worst = report.worst
    assert worst is not None
    assert worst.name == "link:L04"
    assert worst.max_utilization == pytest.approx(1.26)
    assert worst.worst_edge == "pe4:eth1"
    assert [e for e, _ in worst.overloaded] == ["pe4:eth1", "p1:eth3", "p4:eth2", "pe4:eth2"]
    by_name = {s.name: s for s in report.scenarios}
    assert by_name["node:pe1"].excluded == ("d01", "d02", "d03", "d04", "d09", "d10")
    assert by_name["node:pe1"].max_utilization == pytest.approx(0.2712, abs=1e-4)
    assert not by_name["node:pe1"].violated
    assert all(s.kind in SCENARIO_KINDS for s in report.scenarios)


def test_scenario_kind_filter(topo, fib, demands):
    report = analyze_failures(topo, demands, kinds=["srlg"], fib=fib)
    assert [s.name for s in report.scenarios] == ["srlg:10", "srlg:20"]


def test_placement_reduces_failure_violations(topo, fib, demands):
    placement = place_demands(topo, demands, max_util=0.6, fib=fib)
    report = analyze_failures(topo, demands, steering=placement.steering, fib=fib)
    assert len(report.violations) == 11
    assert report.worst is not None
    assert report.worst.max_utilization == pytest.approx(1.26)
    link_l04 = next(s for s in report.scenarios if s.name == "link:L04")
    assert link_l04.max_utilization == pytest.approx(1.0675)


def test_analysis_without_a_shared_cache(topo, demands):
    assert len(analyze_failures(topo, demands, kinds=["link"]).scenarios) == 12


@pytest.mark.parametrize("threshold", [0, -1, 11])
def test_threshold_validation(topo, demands, threshold):
    with pytest.raises(ConstraintError, match="threshold"):
        analyze_failures(topo, demands, threshold=threshold)


def test_unroutable_demands_count_as_violations():
    topo = make_topology([("a", "b", 1), ("b", "c", 1)])
    demands = [Demand("d", "a", "c", 1.0)]
    report = analyze_failures(topo, demands, kinds=["link"])
    broken = {s.name: s for s in report.scenarios}
    assert broken["link:b-c"].unroutable == ("d",)
    assert broken["link:b-c"].violated
    assert broken["link:b-c"].max_utilization == 0.0
    assert broken["link:b-c"].worst_edge is None
