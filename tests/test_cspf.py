"""Tests for constraints, CSPF and Yen's K-shortest-path enumeration."""

from __future__ import annotations

from itertools import islice, pairwise

import networkx as nx
import pytest

from helpers import all_simple_edge_paths, make_topology, random_topology, to_digraph
from srpce.cspf import (
    Constraints,
    best_path,
    compute_path,
    k_shortest_paths,
    make_edge_filter,
    path_satisfies,
    validate_request,
)
from srpce.errors import ConstraintError, NoPathError
from srpce.model import Failure, Path


def nodes_of(path: Path) -> tuple[str, ...]:
    return path.nodes


# ------------------------------------------------------------------------ constraints
def test_from_mapping_defaults_and_full_example():
    assert Constraints.from_mapping(None) == Constraints()
    assert Constraints.from_mapping({}) == Constraints()
    parsed = Constraints.from_mapping(
        {
            "metric": "delay",
            "bandwidth_mbps": 2500,
            "include_any": ["a"],
            "include_all": ["b", "c"],
            "exclude_any": ["d"],
            "exclude_nodes": ["p1"],
            "exclude_links": ["L01"],
            "exclude_srlgs": [10],
            "via": ["p2", "p3"],
            "max_hops": 5,
            "max_delay_us": 9000,
            "max_cost": 77,
        }
    )
    assert parsed.metric == "delay"
    assert parsed.bandwidth_mbps == 2500.0
    assert parsed.include_all == {"b", "c"}
    assert parsed.exclude_srlgs == {10}
    assert parsed.via == ("p2", "p3")
    assert (parsed.max_hops, parsed.max_delay_us, parsed.max_cost) == (5, 9000, 77)
    assert parsed.has_path_level_limits
    assert not Constraints().has_path_level_limits
    assert Constraints().with_bandwidth(7).bandwidth_mbps == 7


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"colour": "red"}, "unknown constraint"),
        ({"bandwidth_mbps": True}, "must be a number"),
        ({"bandwidth_mbps": "lots"}, "must be a number"),
        ({"include_any": "plane-a"}, "list of strings"),
        ({"exclude_nodes": [1, 2]}, "list of strings"),
        ({"exclude_srlgs": "10"}, "list of integers"),
        ({"exclude_srlgs": ["x"]}, "list of integers"),
        ({"exclude_srlgs": [True]}, "list of integers"),
        ({"via": 5}, "list of strings"),
        ({"max_hops": 0}, "positive integer"),
        ({"max_hops": True}, "positive integer"),
        ({"max_delay_us": "9"}, "positive integer"),
    ],
)
def test_from_mapping_rejects_bad_input(data, message):
    with pytest.raises(ConstraintError, match=message):
        Constraints.from_mapping(data)


@pytest.mark.parametrize(
    ("constraints", "message"),
    [
        (Constraints(metric="hops"), "unknown metric"),
        (Constraints(bandwidth_mbps=-1), "must be >= 0"),
        (Constraints(via=("ghost",)), "unknown node 'ghost'"),
        (Constraints(exclude_nodes=frozenset({"ghost"})), "unknown node 'ghost'"),
        (Constraints(exclude_links=frozenset({"L99"})), "unknown link 'L99'"),
        (Constraints(include_any=frozenset({"nope"})), "unknown affinity 'nope'"),
        (Constraints(include_all=frozenset({"nope"})), "unknown affinity 'nope'"),
        (Constraints(exclude_any=frozenset({"nope"})), "unknown affinity 'nope'"),
        (Constraints(exclude_srlgs=frozenset({77})), "unknown SRLG 77"),
        (Constraints(via=("p1", "p1")), "must not repeat"),
        (Constraints(via=("p1",), exclude_nodes=frozenset({"p1"})), "both required and excluded"),
    ],
)
def test_validate_rejects(topo, constraints, message):
    with pytest.raises(ConstraintError, match=message):
        constraints.validate(topo)


def test_describe():
    assert Constraints().describe() == "metric=igp"
    text = Constraints(
        metric="te",
        bandwidth_mbps=100,
        include_any=frozenset({"a"}),
        include_all=frozenset({"b"}),
        exclude_any=frozenset({"c"}),
        exclude_nodes=frozenset({"n"}),
        exclude_links=frozenset({"L1"}),
        exclude_srlgs=frozenset({3, 1}),
        via=("x", "y"),
        max_hops=4,
        max_delay_us=500,
        max_cost=9,
    ).describe()
    for fragment in (
        "metric=te",
        "bandwidth>=100Mbps",
        "include-any=a",
        "include-all=b",
        "exclude-any=c",
        "exclude-nodes=n",
        "exclude-links=L1",
        "exclude-srlgs=1,3",
        "via=x,y",
        "max-hops=4",
        "max-delay=500us",
        "max-cost=9",
    ):
        assert fragment in text


def test_edge_filter_rules(topo):
    chord = topo.edge("p2:eth4")  # affinity lowlat, 100G, no srlg
    ring = topo.edge("pe3:eth2")  # plane-a, 40G, srlg 10
    assert make_edge_filter(Constraints())(chord)
    assert not make_edge_filter(Constraints(exclude_any=frozenset({"lowlat"})))(chord)
    assert make_edge_filter(Constraints(include_any=frozenset({"lowlat", "plane-a"})))(ring)
    assert not make_edge_filter(Constraints(include_any=frozenset({"plane-b"})))(ring)
    assert not make_edge_filter(Constraints(include_all=frozenset({"plane-a", "lowlat"})))(ring)
    assert make_edge_filter(Constraints(include_all=frozenset({"plane-a"})))(ring)
    assert not make_edge_filter(Constraints(exclude_srlgs=frozenset({10})))(ring)
    assert not make_edge_filter(Constraints(exclude_links=frozenset({"L09"})))(chord)
    assert not make_edge_filter(Constraints(exclude_nodes=frozenset({"p4"})))(chord)
    assert not make_edge_filter(Constraints(bandwidth_mbps=50000))(ring)
    assert make_edge_filter(Constraints(bandwidth_mbps=50000))(chord)
    assert make_edge_filter(Constraints(bandwidth_mbps=500))(chord)
    reduced = {chord.id: 400.0}
    assert not make_edge_filter(Constraints(bandwidth_mbps=500), reduced)(chord)
    assert make_edge_filter(Constraints(bandwidth_mbps=500), reduced)(ring)  # unlisted -> full


def test_path_satisfies(topo):
    path = compute_path(topo, "pe1", "pe2")  # 4 hops, 5000us, igp 40
    assert path_satisfies(path, Constraints())
    assert not path_satisfies(path, Constraints(max_hops=3))
    assert path_satisfies(path, Constraints(max_hops=4))
    assert not path_satisfies(path, Constraints(max_delay_us=4999))
    assert not path_satisfies(path, Constraints(max_cost=39))
    assert path_satisfies(path, Constraints(max_cost=40))


# ------------------------------------------------------------------------ compute_path
def test_default_path_is_the_canonical_ecmp_member(topo):
    path = compute_path(topo, "pe1", "pe2")
    assert nodes_of(path) == ("pe1", "p1", "pe4", "p4", "pe2")
    assert path.cost() == 40


def test_delay_metric_prefers_the_chord(topo):
    path = compute_path(topo, "pe1", "pe2", Constraints(metric="delay"))
    assert nodes_of(path) == ("pe1", "p2", "p4", "pe2")
    assert path.cost("delay") == 4000
    assert path.cost("igp") == 45


def test_affinity_constraints(topo):
    top = compute_path(topo, "pe1", "pe2", Constraints(include_any=frozenset({"plane-a"})))
    assert nodes_of(top) == ("pe1", "p2", "pe3", "p3", "pe2")
    bottom = compute_path(topo, "pe2", "pe1", Constraints(include_all=frozenset({"plane-b"})))
    assert nodes_of(bottom) == ("pe2", "p4", "pe4", "p1", "pe1")
    no_chord = compute_path(
        topo, "pe1", "pe2", Constraints(metric="delay", exclude_any=frozenset({"lowlat"}))
    )
    assert no_chord.cost("delay") == 5000
    with pytest.raises(NoPathError):
        compute_path(topo, "pe1", "pe2", Constraints(include_all=frozenset({"plane-a", "plane-b"})))


def test_exclusions(topo):
    assert nodes_of(
        compute_path(topo, "pe1", "pe2", Constraints(exclude_nodes=frozenset({"p2"})))
    ) == (
        "pe1",
        "p1",
        "pe4",
        "p4",
        "pe2",
    )
    via_top = compute_path(topo, "pe1", "pe2", Constraints(exclude_links=frozenset({"L01"})))
    assert nodes_of(via_top) == ("pe1", "p2", "pe3", "p3", "pe2")
    avoid_duct = compute_path(topo, "pe3", "pe4", Constraints(exclude_srlgs=frozenset({10})))
    assert nodes_of(avoid_duct) == ("pe3", "p2", "p1", "pe4")
    parallel = compute_path(topo, "pe1", "pe3", Constraints(exclude_links=frozenset({"L02"})))
    assert [e.id for e in parallel.edges] == ["pe1:eth3", "p2:eth3"]  # over the parallel link L12


def test_bandwidth_constraint_and_residual_map(topo):
    big = compute_path(topo, "pe1", "pe2", Constraints(bandwidth_mbps=50000))
    assert nodes_of(big) == ("pe1", "p2", "p4", "pe2")  # only the 100G chord connects West to East
    with pytest.raises(NoPathError):
        compute_path(topo, "pe1", "pe2", Constraints(bandwidth_mbps=120000))
    with pytest.raises(NoPathError):
        compute_path(
            topo, "pe1", "pe2", Constraints(bandwidth_mbps=50000), available_bw={"p2:eth4": 1000.0}
        )


def test_waypoints(topo):
    via_p2 = compute_path(topo, "pe1", "pe4", Constraints(via=("p2",)))
    assert nodes_of(via_p2) == ("pe1", "p2", "p1", "pe4")
    ordered = compute_path(topo, "pe1", "pe2", Constraints(via=("p1", "p2")))
    assert nodes_of(ordered) == ("pe1", "p1", "p2", "pe3", "p3", "pe2")
    reverse_order = compute_path(topo, "pe1", "pe2", Constraints(via=("p2", "p1")))
    assert nodes_of(reverse_order)[:4] == ("pe1", "p2", "p1", "pe4")
    assert len(set(nodes_of(reverse_order))) == len(nodes_of(reverse_order))  # loop-free


def test_waypoint_unreachable_and_path_limits(topo):
    with pytest.raises(NoPathError):
        compute_path(
            topo, "pe1", "pe2", Constraints(via=("p1",), exclude_nodes=frozenset({"pe4", "p2"}))
        )
    with pytest.raises(NoPathError):
        compute_path(topo, "pe1", "pe2", Constraints(via=("p1", "p2"), max_hops=3))


def test_path_level_limits_walk_further_candidates(topo):
    three_hops = compute_path(topo, "pe1", "pe2", Constraints(max_hops=3))
    assert nodes_of(three_hops) == ("pe1", "p2", "p4", "pe2")
    with pytest.raises(NoPathError):
        compute_path(topo, "pe1", "pe2", Constraints(max_hops=2))
    delay_ok = compute_path(topo, "pe1", "pe2", Constraints(max_delay_us=4500))
    assert delay_ok.delay_us == 4000
    assert delay_ok.cost("igp") == 45
    with pytest.raises(NoPathError):
        compute_path(topo, "pe1", "pe2", Constraints(metric="delay", max_delay_us=3999))
    with pytest.raises(NoPathError):
        compute_path(topo, "pe1", "pe2", Constraints(max_cost=39))
    assert compute_path(topo, "pe1", "pe2", Constraints(max_cost=40)).cost() == 40


def test_candidate_limit_bounds_the_search(topo):
    with pytest.raises(NoPathError, match=r"max-hops=3 \(examined at most 1 candidate paths\)"):
        compute_path(topo, "pe1", "pe2", Constraints(max_hops=3), k_limit=1)
    with pytest.raises(NoPathError) as plain:  # edge-level failures are not bounded by k_limit
        compute_path(topo, "pe1", "pe2", Constraints(exclude_nodes=frozenset({"p1", "p2"})))
    assert "examined" not in str(plain.value)


@pytest.mark.parametrize(
    ("src", "dst", "constraints", "message"),
    [
        ("pe1", "pe1", Constraints(), "must be different"),
        ("pe1", "ghost", Constraints(), "unknown node"),
        ("ghost", "pe1", Constraints(), "unknown node"),
        ("pe1", "pe2", Constraints(exclude_nodes=frozenset({"pe1"})), "exclude_nodes"),
        ("pe1", "pe2", Constraints(exclude_nodes=frozenset({"pe2"})), "exclude_nodes"),
        ("pe1", "pe2", Constraints(metric="x"), "unknown metric"),
    ],
)
def test_request_validation(topo, src, dst, constraints, message):
    with pytest.raises(ConstraintError, match=message):
        validate_request(topo, src, dst, constraints)
    with pytest.raises(ConstraintError, match=message):
        compute_path(topo, src, dst, constraints)


def test_no_path_message_describes_constraints(topo):
    with pytest.raises(NoPathError, match="pe1 -> pe2 satisfies: metric=igp exclude-nodes=p1,p2"):
        compute_path(topo, "pe1", "pe2", Constraints(exclude_nodes=frozenset({"p1", "p2"})))


def test_best_path_returns_none_when_unreachable(topo):
    flt = make_edge_filter(Constraints())
    failure = Failure(nodes=frozenset({"pe2"}))
    assert best_path(topo, "pe1", "pe2", Constraints(), flt, failure=failure) is None


# ----------------------------------------------------------------------------- Yen
def test_k_shortest_paths_on_the_example(topo):
    costs = [p.cost() for p in islice(k_shortest_paths(topo, "pe1", "pe2"), 6)]
    assert costs[:3] == [40, 40, 45]
    assert costs == sorted(costs)


def test_k_shortest_is_lazy_and_handles_unreachable(topo):
    iterator = k_shortest_paths(topo, "pe1", "pe2")
    assert next(iterator).cost() == 40
    assert (
        list(k_shortest_paths(topo, "pe1", "pe2", failure=Failure(nodes=frozenset({"pe2"})))) == []
    )


def test_k_shortest_respects_filter_and_failure(topo):
    no_chord = list(k_shortest_paths(topo, "pe1", "pe2", edge_filter=lambda e: e.link_id != "L09"))
    assert all("L09" not in p.link_ids for p in no_chord)
    failed = list(k_shortest_paths(topo, "pe1", "pe2", failure=topo.failure_link("L01")))
    assert all("L01" not in p.link_ids for p in failed)


@pytest.mark.parametrize("seed", range(30))
def test_yen_matches_networkx_costs(seed):
    topo = random_topology(seed, nodes=6 + seed % 3, extra=4 + seed % 4)
    graph = to_digraph(topo)
    names = sorted(topo.nodes)
    src, dst = names[0], names[-1]
    ours = [p.cost() for p in islice(k_shortest_paths(topo, src, dst), 15)]
    theirs = [
        sum(graph[a][b]["weight"] for a, b in pairwise(path))
        for path in islice(nx.shortest_simple_paths(graph, src, dst, weight="weight"), 15)
    ]
    assert ours == theirs


@pytest.mark.parametrize("seed", range(20))
@pytest.mark.parametrize("parallel", [False, True])
def test_yen_enumerates_every_simple_path_exactly_once(seed, parallel):
    topo = random_topology(seed, nodes=6, extra=4, parallel=parallel)
    names = sorted(topo.nodes)
    src, dst = names[1], names[-1]
    found = list(k_shortest_paths(topo, src, dst))
    expected = all_simple_edge_paths(topo, src, dst)
    assert len(found) == len({p.edge_ids for p in found}) == len(expected)
    assert {p.edge_ids for p in found} == {tuple(e.id for e in p) for p in expected}
    assert [p.cost() for p in found] == sorted(p.cost() for p in found)
    for path in found:
        assert len(set(path.nodes)) == len(path.nodes)  # loop-free


def test_parallel_links_yield_distinct_candidates():
    topo = make_topology([("a", "b", 1), ("a", "b", 2), ("b", "c", 1)])
    paths = list(k_shortest_paths(topo, "a", "c"))
    assert [p.cost() for p in paths] == [2, 3]
    assert paths[0].edge_ids != paths[1].edge_ids
