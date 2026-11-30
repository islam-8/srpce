"""Tests for TI-LFA protection computation and coverage analysis."""

from __future__ import annotations

import dataclasses

import networkx as nx
import pytest
import yaml

from helpers import EXAMPLES, make_topology, random_topology, reachable_without
from srpce.errors import ConstraintError
from srpce.model import Failure
from srpce.segments import segment_labels
from srpce.spf import FibCache
from srpce.tilfa import (
    PROTECTION_MODES,
    STATUS_ECMP,
    STATUS_NONE,
    STATUS_REPAIR,
    CoverageReport,
    analyze_tilfa,
    compute_protection,
    protection_failure,
    repair_forwards_safely,
)
from srpce.topology import topology_from_dict


# ----------------------------------------------------------------- the example network
@pytest.mark.parametrize(
    ("mode", "repaired", "ecmp", "depths", "shapes"),
    [
        (
            "link",
            50,
            12,
            {1: 44, 2: 6},
            {"adjacency": 4, "distant-pq": 6, "ecmp": 12, "pq-node": 40},
        ),
        (
            "node",
            50,
            12,
            {1: 42, 2: 8},
            {"adjacency": 2, "distant-pq": 8, "ecmp": 12, "pq-node": 40},
        ),
        ("srlg", 51, 11, {1: 41, 2: 10}, {"distant-pq": 10, "ecmp": 11, "pq-node": 41}),
    ],
)
def test_example_coverage_is_complete(topo, fib, mode, repaired, ecmp, depths, shapes):
    report = analyze_tilfa(topo, mode, fib=fib)
    assert report.total == 62
    assert (report.repaired, report.ecmp, report.unprotected) == (repaired, ecmp, ())
    assert report.coverage_pct == 100.0
    assert report.depth_histogram == depths
    assert report.max_depth == 2
    assert report.type_histogram == shapes
    assert report.msd_violations(topo) == ()
    assert report.average_depth == pytest.approx(sum(k * v for k, v in depths.items()) / repaired)
    assert report.average_stretch > 0
    assert all(repair_forwards_safely(topo, fib, p) for p in report.protections)


def test_parallel_circuit_gives_an_adjacency_repair_for_link_protection(topo, fib):
    protection = compute_protection(topo, fib, "pe1", topo.edge("pe1:eth2"), "pe3", "link")
    assert protection is not None
    assert (protection.status, protection.applied_mode) == (STATUS_REPAIR, "link")
    assert segment_labels(protection.repair) == [24002]
    assert protection.repair_type == "adjacency"
    assert protection.backup_path == ("pe1", "p2", "pe3")
    assert (protection.primary_cost, protection.backup_cost, protection.stretch) == (20, 25, 5)
    assert protection.backup_edges == ("pe1:eth3",)
    assert protection.depth == 1


def test_srlg_protection_must_avoid_the_shared_duct(topo, fib):
    protection = compute_protection(topo, fib, "pe1", topo.edge("pe1:eth2"), "pe3", "srlg")
    assert protection is not None
    assert protection.applied_mode == "srlg"
    assert segment_labels(protection.repair) == [16011]  # via p1: L12 shares SRLG 20 with L02
    assert protection.backup_path == ("pe1", "p1", "p2", "pe3")
    assert protection.repair_type == "pq-node"


def test_ecmp_alternative_needs_no_repair_list(topo, fib):
    protection = compute_protection(topo, fib, "pe1", topo.edge("pe1:eth1"), "pe2", "link")
    assert protection is not None
    assert protection.status == STATUS_ECMP
    assert protection.repair == ()
    assert protection.backup_edges == ("pe1:eth2",)
    assert protection.repair_type == "ecmp"
    assert protection.depth == 0
    assert protection.backup_cost == protection.primary_cost == 40


def test_node_protection_falls_back_to_link_protection_for_the_neighbour_itself(topo, fib):
    toward_neighbour = compute_protection(topo, fib, "p2", topo.edge("p2:eth3"), "pe3", "node")
    assert toward_neighbour is not None
    assert (toward_neighbour.requested_mode, toward_neighbour.applied_mode) == ("node", "link")
    assert segment_labels(toward_neighbour.repair) == [16014]
    beyond = compute_protection(topo, fib, "p2", topo.edge("p2:eth3"), "p3", "node")
    assert beyond is not None
    assert beyond.applied_mode == "node"
    assert repair_forwards_safely(topo, fib, beyond)


def test_nothing_to_protect_when_the_link_is_not_a_primary_next_hop(topo, fib):
    assert compute_protection(topo, fib, "pe1", topo.edge("pe1:eth3"), "pe3") is None  # L12 unused
    assert compute_protection(topo, fib, "pe1", topo.edge("pe1:eth1"), "pe1") is None  # self
    assert compute_protection(topo, fib, "pe1", topo.edge("pe1:eth1"), "p2") is None  # other way


def test_request_validation(topo, fib):
    with pytest.raises(ConstraintError, match="does not leave pe1"):
        compute_protection(topo, fib, "pe1", topo.edge("p1:eth1"), "pe2")
    with pytest.raises(ConstraintError, match="unknown protection mode"):
        compute_protection(topo, fib, "pe1", topo.edge("pe1:eth1"), "pe2", "fibre")
    with pytest.raises(ConstraintError, match="unknown protection mode"):
        analyze_tilfa(topo, "fibre")
    with pytest.raises(ConstraintError, match="unknown protection mode"):
        protection_failure(topo, topo.edge("pe1:eth1"), "fibre")
    with pytest.raises(ConstraintError, match="unknown PLR node 'ghost'"):
        analyze_tilfa(topo, plr="ghost")
    with pytest.raises(ConstraintError, match="unknown destination node 'ghost'"):
        analyze_tilfa(topo, destination="ghost")


def test_protection_failure_contents(topo):
    edge = topo.edge("pe1:eth2")  # L02, in SRLG 20 together with L12
    link, applied = protection_failure(topo, edge, "link")
    assert (link.links, applied) == ({"L02"}, "link")
    node, applied = protection_failure(topo, edge, "node")
    assert (node.nodes, applied) == ({"p2"}, "node")
    srlg, applied = protection_failure(topo, edge, "srlg")
    assert (srlg.links, applied) == ({"L02", "L12"}, "srlg")
    plain, applied = protection_failure(topo, topo.edge("pe1:eth1"), "srlg")  # L01 has no SRLG
    assert (plain.links, applied) == ({"L01"}, "link")


def test_analysis_can_be_restricted_to_a_plr_and_destination(topo, fib):
    focused = analyze_tilfa(topo, "link", fib=fib, plr="pe1", destination="pe3")
    assert [p.protected_edge for p in focused.protections] == ["pe1:eth2"]
    # pe1 reaches p1, pe4, p4, pe2 over L01 and p2, pe3, p3, pe2 over L02 (L12 is never primary).
    assert analyze_tilfa(topo, plr="pe1", fib=fib).total == 8
    assert analyze_tilfa(topo, plr="pe1", destination="pe1", fib=fib).total == 0
    assert analyze_tilfa(topo).total == 62  # builds its own cache


def test_msd_violations_are_reported(topo):
    document = yaml.safe_load((EXAMPLES / "backbone.yaml").read_text(encoding="utf-8"))
    for node in document["nodes"]:
        node["msd"] = 1
    tight = topology_from_dict(document)
    report = analyze_tilfa(tight, "link")
    violations = report.msd_violations(tight)
    assert len(violations) == 6
    assert all(p.depth == 2 for p in violations)
    assert all(p.repair_type == "distant-pq" for p in violations)


def test_repair_validation_catches_a_broken_repair(topo, fib):
    protection = compute_protection(topo, fib, "pe1", topo.edge("pe1:eth2"), "pe3", "link")
    assert protection is not None
    assert repair_forwards_safely(topo, fib, protection)
    stripped = dataclasses.replace(protection, repair=())  # PLR would use the dead link
    assert not repair_forwards_safely(topo, fib, stripped)
    wrong = dataclasses.replace(protection, backup_cost=protection.backup_cost + 1)
    assert not repair_forwards_safely(topo, fib, wrong)
    ecmp = compute_protection(topo, fib, "pe1", topo.edge("pe1:eth1"), "pe2", "link")
    assert ecmp is not None
    assert repair_forwards_safely(topo, fib, ecmp)


# ------------------------------------------------------------------ hand-built cases
def test_triangle_needs_an_adjacency_sid_towards_the_longer_link():
    topo = make_topology([("a", "b", 1), ("b", "c", 1), ("a", "c", 3)])
    fib = FibCache(topo)
    protection = compute_protection(topo, fib, "a", topo.edge("a:eth1"), "b")
    assert protection is not None
    assert protection.status == STATUS_REPAIR
    assert segment_labels(protection.repair) == [topo.edge("a:eth2").adj_sid]
    assert protection.backup_path == ("a", "c", "b")
    assert (protection.primary_cost, protection.backup_cost, protection.stretch) == (1, 4, 3)
    assert repair_forwards_safely(topo, fib, protection)


def test_bridges_are_reported_as_unprotected():
    topo = make_topology([("a", "b", 1), ("b", "c", 1)])
    report = analyze_tilfa(topo, "link")
    assert report.total == 6
    assert len(report.unprotected) == 6
    assert report.coverage_pct == 0.0
    assert report.repaired == 0
    assert report.ecmp == 0
    assert all(p.status == STATUS_NONE and not p.protected for p in report.protections)
    assert all("unreachable" in p.reason for p in report.protections)
    assert all(p.repair_type == "none" for p in report.protections)
    assert report.depth_histogram == {}
    assert report.max_depth == 0
    assert report.average_depth == 0.0
    assert report.average_stretch == 0.0


def test_empty_report_is_fully_covered():
    empty = CoverageReport(topology="x", mode="link", protections=())
    assert empty.coverage_pct == 100.0
    assert empty.total == 0


def test_unprotected_entries_pass_the_safety_check_as_unprotected(topo, fib):
    bridge = make_topology([("a", "b", 1), ("b", "c", 1)])
    protection = compute_protection(bridge, FibCache(bridge), "b", bridge.edge("b:eth2"), "c")
    assert protection is not None
    assert protection.status == STATUS_NONE
    assert not repair_forwards_safely(bridge, FibCache(bridge), protection)


def test_long_detour_needs_two_node_sids():
    topo = make_topology(
        [("a", "b", 1), ("b", "d", 1), ("a", "c", 5), ("c", "e", 5), ("e", "d", 5)]
    )
    fib = FibCache(topo)
    protection = compute_protection(topo, fib, "a", topo.edge("a:eth1"), "d")
    assert protection is not None
    assert protection.status == STATUS_REPAIR
    assert repair_forwards_safely(topo, fib, protection)
    assert protection.backup_path == ("a", "c", "e", "d")
    # Node SIDs of e or d would follow the short path through the failed link, so the
    # repair walks the detour with node SIDs of c and e (then the packet's own SID of d).
    assert segment_labels(protection.repair) == [topo.label("c"), topo.label("e")]
    assert protection.repair_type == "distant-pq"
    assert protection.depth == 2


# ----------------------------------------------------------- randomised verification
def surviving_graph(topo, failure) -> nx.MultiDiGraph:
    graph = nx.MultiDiGraph()
    graph.add_nodes_from(n for n in topo.nodes if n not in failure.nodes)
    for edge in topo.edges.values():
        if not failure.blocks(edge):
            graph.add_edge(edge.src, edge.dst, weight=edge.igp_metric)
    return graph


@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("mode", PROTECTION_MODES)
@pytest.mark.parametrize("seed", range(20))
def test_every_protection_is_safe_and_optimal(seed, mode, parallel):
    topo = random_topology(
        seed + 300, nodes=6 + seed % 3, extra=3 + seed % 5, parallel=parallel, srlgs=2, max_metric=3
    )
    fib = FibCache(topo)
    full = surviving_graph(topo, Failure())
    for p in analyze_tilfa(topo, mode, fib=fib).protections:
        edge = topo.edge(p.protected_edge)
        failure, _ = protection_failure(topo, edge, p.applied_mode)
        assert p.primary_cost == nx.shortest_path_length(
            full, p.plr, p.destination, weight="weight"
        )
        survivors = surviving_graph(topo, failure)
        connected = reachable_without(topo, p.plr, p.destination, failure.links, failure.nodes)
        assert p.protected == connected  # topology independence: only a partition defeats TI-LFA
        if not connected:
            assert p.status == STATUS_NONE
            assert p.reason
            continue
        post = nx.shortest_path_length(survivors, p.plr, p.destination, weight="weight")
        assert repair_forwards_safely(topo, fib, p)
        if p.status == STATUS_REPAIR:
            assert p.backup_cost == post
            assert p.repair
            assert not failure.blocks(topo.edge(p.backup_edges[0]))
        else:
            assert p.status == STATUS_ECMP
            assert post == p.primary_cost == p.backup_cost
            assert p.backup_edges
            assert not p.repair
            assert all(not failure.blocks(topo.edge(e)) for e in p.backup_edges)
