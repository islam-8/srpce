"""Tests for the SPF engine, ECMP DAGs and the FIB cache."""

from __future__ import annotations

import networkx as nx
import pytest

from helpers import make_topology, random_topology, to_digraph
from srpce.errors import ConstraintError, TopologyError
from srpce.model import Failure
from srpce.spf import FibCache, spf

TOP = ["pe1:eth2", "p2:eth3", "pe3:eth2", "p3:eth3"]
BOTTOM = ["pe1:eth1", "p1:eth3", "pe4:eth1", "p4:eth4"]


def test_distances_from_pe1(topo):
    tree = spf(topo, "pe1")
    assert tree.dist == {
        "pe1": 0,
        "p1": 10,
        "p2": 10,
        "pe3": 20,
        "pe4": 20,
        "p3": 30,
        "p4": 30,
        "pe2": 40,
    }
    assert tree.metric == "igp"
    assert tree.source == "pe1"
    assert tree.reachable("pe2")


def test_ecmp_dag_and_paths_to_pe2(topo):
    tree = spf(topo, "pe1")
    assert tree.path_count("pe2") == 2
    assert sorted(tree.dag("pe2")) == sorted(TOP + BOTTOM)
    assert [e.id for e in tree.first_hops("pe2")] == ["pe1:eth1", "pe1:eth2"]
    paths = [tuple(e.id for e in p) for p in tree.iter_paths("pe2")]
    assert paths == [tuple(BOTTOM), tuple(TOP)]  # lexicographic by edge id
    assert tuple(e.id for e in tree.shortest_path("pe2") or ()) == tuple(BOTTOM)
    assert len(list(tree.iter_paths("pe2", limit=1))) == 1


def test_unique_path_has_single_hop_and_parents(topo):
    tree = spf(topo, "pe1")
    assert tree.path_count("pe3") == 1
    assert [e.id for e in tree.parents_of("pe3")] == ["p2:eth3"]
    assert tree.parents_of("pe1") == ()
    assert [e.id for e in tree.first_hops("pe3")] == ["pe1:eth2"]


def test_source_edge_cases(topo):
    tree = spf(topo, "pe1")
    assert tree.path_count("pe1") == 1
    assert tree.dag("pe1") == {}
    assert tree.first_hops("pe1") == ()
    assert list(tree.iter_paths("pe1")) == []
    assert tree.shortest_path("pe1") is None


def test_alternative_metrics(topo):
    assert spf(topo, "pe1", "delay").dist["pe2"] == 4000
    assert spf(topo, "pe1", "te").dist["pe2"] == 40
    delay_path = spf(topo, "pe1", "delay").shortest_path("pe2")
    assert delay_path is not None
    assert [e.dst for e in delay_path] == ["p2", "p4", "pe2"]


def test_failure_makes_destination_unreachable(topo):
    tree = spf(topo, "pe1", failure=Failure(nodes=frozenset({"pe2"})))
    assert not tree.reachable("pe2")
    assert tree.path_count("pe2") == 0
    assert tree.dag("pe2") == {}
    assert tree.first_hops("pe2") == ()
    assert tree.shortest_path("pe2") is None


def test_link_failure_changes_ecmp(topo):
    tree = spf(topo, "pe1", failure=topo.failure_link("L01"))
    assert tree.path_count("pe2") == 1
    assert [e.id for e in tree.first_hops("pe2")] == ["pe1:eth2"]


def test_blocked_edges_nodes_and_filters(topo):
    assert spf(topo, "pe1", blocked_edges=frozenset({"pe1:eth1"})).path_count("pe2") == 1
    assert spf(topo, "pe1", blocked_nodes=frozenset({"p1", "p2"})).dist == {"pe1": 0}
    only_fast = spf(topo, "pe1", edge_filter=lambda e: e.bandwidth_mbps >= 100000)
    assert "pe3" not in only_fast.dist or only_fast.dist["pe3"] > 20


def test_parallel_links_are_separate_ecmp_next_hops():
    topo = make_topology([("a", "b", 5), ("a", "b", 5), ("b", "c", 1)])
    tree = spf(topo, "a")
    assert tree.dist["b"] == 5
    assert tree.path_count("b") == 2
    assert tree.path_count("c") == 2
    assert [e.id for e in tree.first_hops("c")] == ["a:eth1", "a:eth2"]


def test_unknown_source_and_metric(topo):
    with pytest.raises(TopologyError):
        spf(topo, "ghost")
    with pytest.raises(ConstraintError):
        spf(topo, "pe1", "hops")


def test_fib_cache_memoises_and_separates_failures(topo):
    cache = FibCache(topo)
    first = cache.tree("pe1")
    assert cache.tree("pe1") is first
    assert cache.tree("pe1", "igp", Failure()) is first  # an empty failure is no failure
    failed = cache.tree("pe1", "igp", topo.failure_link("L01"))
    assert failed is not first
    assert failed.path_count("pe2") == 1
    assert cache.tree("pe1", "igp", Failure(links=frozenset({"L01"}), name="other")) is failed
    assert cache.tree("pe1", "delay") is not first


@pytest.mark.parametrize("seed", range(25))
@pytest.mark.parametrize(
    ("attr", "metric"), [("igp_metric", "igp"), ("delay_us", "delay"), ("te_metric", "te")]
)
def test_spf_matches_networkx(seed, attr, metric):
    topo = random_topology(seed, nodes=5 + seed % 4, extra=3 + seed % 5)
    graph = to_digraph(topo, attr)
    for source in topo.nodes:
        tree = spf(topo, source, metric)
        expected = nx.single_source_dijkstra_path_length(graph, source, weight="weight")
        assert tree.dist == expected
        for target in topo.nodes:
            if target == source:
                continue
            reference = {
                tuple(path)
                for path in nx.all_shortest_paths(graph, source, target, weight="weight")
            }
            ours = {(source, *(edge.dst for edge in path)) for path in tree.iter_paths(target)}
            assert ours == reference
            assert tree.path_count(target) == len(reference)
            dag_edges = {(e.src, e.dst) for e in tree.dag(target).values()}
            reference_edges = {(p[i], p[i + 1]) for p in reference for i in range(len(p) - 1)}
            assert dag_edges == reference_edges
            assert {e.dst for e in tree.first_hops(target)} == {p[1] for p in reference}
