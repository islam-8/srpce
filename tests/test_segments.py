"""Tests for segment-list encoding and the forwarding simulator."""

from __future__ import annotations

import dataclasses
import random
from collections.abc import Callable
from itertools import islice

import networkx as nx
import pytest

from helpers import random_topology, to_digraph
from srpce.cspf import Constraints, compute_path, k_shortest_paths, make_edge_filter
from srpce.errors import ConstraintError, SrpceError, TopologyError
from srpce.model import Edge, Failure, Path
from srpce.segments import (
    EncodeMode,
    adj_segment,
    encode_path,
    node_segment,
    segment_labels,
    simulate_forwarding,
    verify_encoding,
)
from srpce.spf import FibCache

TOP = ("pe1:eth2", "p2:eth3", "pe3:eth2", "p3:eth3")
BOTTOM = ("pe1:eth1", "p1:eth3", "pe4:eth1", "p4:eth4")


def path_of(topo, *edge_ids: str) -> Path:
    return Path(tuple(topo.edge(edge_id) for edge_id in edge_ids))


# ---------------------------------------------------------------------- the example
def test_exact_encoding_of_both_ecmp_members(topo, fib):
    bottom = encode_path(topo, path_of(topo, *BOTTOM).edges, fib=fib)
    assert segment_labels(bottom) == [16014, 16002]  # p4, pe2
    top = encode_path(topo, path_of(topo, *TOP).edges, fib=fib)
    assert segment_labels(top) == [16013, 16002]  # p3, pe2


def test_exact_encoding_of_the_chord_path_needs_three_labels(topo, fib):
    chord = compute_path(topo, "pe1", "pe2", Constraints(metric="delay"))
    segments = encode_path(topo, chord.edges, fib=fib)
    assert segment_labels(segments) == [16012, 16014, 16002]
    assert [s.kind for s in segments] == ["node", "node", "node"]


def test_adjacency_sid_selects_one_of_two_parallel_links(topo, fib):
    path = path_of(topo, "pe1:eth3", "p2:eth3")  # pe1 -> p2 over L12 -> pe3
    segments = encode_path(topo, path.edges, fib=fib)
    assert segment_labels(segments) == [24002, 16003]
    assert [s.kind for s in segments] == ["adjacency", "node"]


def test_ecmp_safe_collapses_to_a_single_node_sid(topo, fib):
    bottom = path_of(topo, *BOTTOM)
    segments = encode_path(topo, bottom.edges, mode=EncodeMode.ECMP_SAFE, fib=fib)
    assert segment_labels(segments) == [16002]
    result = simulate_forwarding(topo, "pe1", segments, fib=fib)
    assert set(result.paths) == {TOP, BOTTOM}


def test_ecmp_safe_respects_the_acceptance_predicate(topo, fib):
    top = path_of(topo, *TOP)
    plane_a = make_edge_filter(Constraints(include_any=frozenset({"plane-a"})))
    segments = encode_path(topo, top.edges, mode=EncodeMode.ECMP_SAFE, edge_ok=plane_a, fib=fib)
    assert segment_labels(segments) == [16013, 16002]  # cannot spray into plane B
    verify_encoding(topo, top, segments, mode=EncodeMode.ECMP_SAFE, edge_ok=plane_a, fib=fib)


def test_encode_path_without_a_shared_cache_works(topo):
    segments = encode_path(topo, path_of(topo, *BOTTOM).edges)
    assert segment_labels(segments) == [16014, 16002]


def test_empty_path_cannot_be_encoded(topo):
    with pytest.raises(ConstraintError, match="empty path"):
        encode_path(topo, [])


def test_segment_descriptions_and_helpers(topo):
    node = node_segment(topo, "p2")
    assert (node.kind, node.label, node.describe()) == ("node", 16012, "node p2 (16012)")
    adjacency = adj_segment(topo, topo.edge("p2:eth4"))
    assert adjacency.kind == "adjacency"
    assert adjacency.label == 24003
    assert adjacency.describe() == "adj p2->p4 via eth4 (24003)"
    assert (adjacency.node, adjacency.neighbor) == ("p2", "p4")
    assert segment_labels([node, adjacency]) == [16012, 24003]
    ghost: Edge = dataclasses.replace(topo.edge("p2:eth4"), id="zz:eth9")
    with pytest.raises(TopologyError):
        adj_segment(topo, ghost)


# --------------------------------------------------------------------------- simulator
def test_simulation_of_exact_and_ecmp_lists(topo, fib):
    exact = simulate_forwarding(
        topo, "pe1", [node_segment(topo, "p4"), node_segment(topo, "pe2")], fib=fib
    )
    assert exact.paths == (BOTTOM,)
    assert exact.end_nodes == {"pe2"}
    assert exact.dropped == ()
    sprayed = simulate_forwarding(topo, "pe1", [node_segment(topo, "pe2")], fib=fib)
    assert set(sprayed.paths) == {TOP, BOTTOM}
    assert sprayed.path_costs(topo) == (40, 40)
    assert sprayed.path_costs(topo, "delay") == (5000, 5000)


def test_simulator_without_cache_and_head_end_segment(topo):
    here = simulate_forwarding(topo, "pe1", [node_segment(topo, "pe1")])
    assert here.paths == ((),)
    assert here.end_nodes == {"pe1"}


def test_pre_convergence_versus_converged_forwarding(topo, fib):
    failure = topo.failure_link("L01")
    list_ = [node_segment(topo, "pe2")]
    pre = simulate_forwarding(topo, "pe1", list_, fib=fib, down=failure)
    assert pre.paths == (TOP,)
    assert len(pre.dropped) == 1
    assert "pe1:eth1" in pre.dropped[0]
    post = simulate_forwarding(topo, "pe1", list_, fib=fib, fib_failure=failure, down=failure)
    assert post.paths == (TOP,)
    assert post.dropped == ()


def test_unreachable_node_sid_is_dropped(topo, fib):
    result = simulate_forwarding(
        topo,
        "pe1",
        [node_segment(topo, "pe2")],
        fib=fib,
        fib_failure=Failure(nodes=frozenset({"pe2"})),
    )
    assert result.paths == ()
    assert result.end_nodes == frozenset()
    assert "no route to node SID of pe2" in result.dropped[0]


def test_adjacency_segment_rules(topo, fib):
    adjacency = adj_segment(topo, topo.edge("pe1:eth3"))
    wrong_node = simulate_forwarding(topo, "p1", [adjacency], fib=fib)
    assert wrong_node.paths == ()
    assert "belongs to pe1" in wrong_node.dropped[0]
    dead = simulate_forwarding(topo, "pe1", [adjacency], fib=fib, down=topo.failure_link("L12"))
    assert dead.paths == ()
    assert "adjacency pe1:eth3 is down" in dead.dropped[0]
    chained = simulate_forwarding(topo, "pe1", [adjacency, node_segment(topo, "pe3")], fib=fib)
    assert chained.paths == (("pe1:eth3", "p2:eth3"),)


def test_simulator_refuses_to_explode(topo, fib):
    twice = [node_segment(topo, "pe2"), node_segment(topo, "pe1")]
    assert len(simulate_forwarding(topo, "pe1", twice, fib=fib).paths) == 4
    with pytest.raises(ConstraintError, match="more than 3 ECMP paths"):
        simulate_forwarding(topo, "pe1", twice, fib=fib, max_paths=3)


# ------------------------------------------------------------------ verify_encoding
def test_verify_encoding_detects_wrong_segment_lists(topo, fib):
    bottom = path_of(topo, *BOTTOM)
    ecmp_list = [node_segment(topo, "pe2")]
    with pytest.raises(SrpceError, match="does not pin the intended path"):
        verify_encoding(topo, bottom, ecmp_list, fib=fib)
    with pytest.raises(SrpceError, match="ends at"):
        verify_encoding(topo, bottom, [node_segment(topo, "p4")], fib=fib)
    foreign = [adj_segment(topo, topo.edge("p1:eth1"))]
    with pytest.raises(SrpceError, match="drops traffic"):
        verify_encoding(topo, bottom, foreign, fib=fib)
    chord = compute_path(topo, "pe1", "pe2", Constraints(metric="delay"))
    with pytest.raises(SrpceError, match="does not include the intended path"):
        verify_encoding(topo, chord, ecmp_list, mode=EncodeMode.ECMP_SAFE, fib=fib)
    plane_b = make_edge_filter(Constraints(include_any=frozenset({"plane-b"})))
    with pytest.raises(SrpceError, match="violates constraints"):
        verify_encoding(
            topo, bottom, ecmp_list, mode=EncodeMode.ECMP_SAFE, edge_ok=plane_b, fib=fib
        )


def test_verify_encoding_accepts_encoder_output(topo, fib):
    for path in islice(k_shortest_paths(topo, "pe3", "pe4"), 8):
        verify_encoding(topo, path, encode_path(topo, path.edges, fib=fib), fib=fib)
        relaxed = encode_path(topo, path.edges, mode=EncodeMode.ECMP_SAFE, fib=fib)
        verify_encoding(topo, path, relaxed, mode=EncodeMode.ECMP_SAFE, fib=fib)


# ---------------------------------------------------------- randomised property checks
def minimal_segment_count(graph: nx.DiGraph, nodes: list[str]) -> int:
    """Independent dynamic-programming minimum, using networkx to judge node-SID validity."""
    last = len(nodes) - 1
    best = [0] + [10**9] * last
    for i in range(last):
        for j in range(i + 1, last + 1):
            sub = nodes[i : j + 1]
            adjacency = j == i + 1  # an adjacency SID can always cover a single link
            unique = [
                list(p) for p in nx.all_shortest_paths(graph, nodes[i], nodes[j], weight="weight")
            ] == [sub]
            if adjacency or unique:
                best[j] = min(best[j], best[i] + 1)
    return best[last]


@pytest.mark.parametrize("seed", range(40))
def test_exact_encoding_is_correct_and_minimal(seed):
    topo = random_topology(seed, nodes=6 + seed % 3, extra=4 + seed % 4)
    graph = to_digraph(topo)
    fib = FibCache(topo)
    names = sorted(topo.nodes)
    for src, dst in [(names[0], names[-1]), (names[1], names[-2]), (names[2], names[0])]:
        for path in islice(k_shortest_paths(topo, src, dst), 4):
            segments = encode_path(topo, path.edges, fib=fib)
            result = simulate_forwarding(topo, src, segments, fib=fib)
            assert result.paths == (path.edge_ids,)
            assert result.end_nodes == {dst}
            assert not result.dropped
            assert len(segments) == minimal_segment_count(graph, list(path.nodes))


@pytest.mark.parametrize("seed", range(25))
def test_exact_encoding_is_correct_with_parallel_links(seed):
    topo = random_topology(seed + 900, nodes=6, extra=6, parallel=True, max_metric=3)
    fib = FibCache(topo)
    names = sorted(topo.nodes)
    for path in islice(k_shortest_paths(topo, names[0], names[-1]), 6):
        segments = encode_path(topo, path.edges, fib=fib)
        result = simulate_forwarding(topo, names[0], segments, fib=fib)
        assert result.paths == (path.edge_ids,)
        assert not result.dropped


def restricted(allowed: set[str]) -> Callable[[Edge], bool]:
    return lambda edge: edge.id in allowed


@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("seed", range(30))
def test_ecmp_safe_encoding_is_valid_and_never_longer(seed, parallel):
    topo = random_topology(seed + 500, nodes=7, extra=5, parallel=parallel, max_metric=3)
    fib = FibCache(topo)
    rng = random.Random(seed)
    names = sorted(topo.nodes)
    src, dst = names[0], names[-1]
    for path in islice(k_shortest_paths(topo, src, dst), 4):
        exact = encode_path(topo, path.edges, fib=fib)
        relaxed = encode_path(topo, path.edges, mode=EncodeMode.ECMP_SAFE, fib=fib)
        assert len(relaxed) <= len(exact)
        result = simulate_forwarding(topo, src, relaxed, fib=fib)
        assert path.edge_ids in result.paths
        assert result.end_nodes == {dst}
        assert not result.dropped

        allowed = {e.id for e in topo.edges.values() if rng.random() < 0.7} | set(path.edge_ids)
        predicate = restricted(allowed)
        narrowed = encode_path(
            topo, path.edges, mode=EncodeMode.ECMP_SAFE, edge_ok=predicate, fib=fib
        )
        result = simulate_forwarding(topo, src, narrowed, fib=fib)
        assert path.edge_ids in result.paths
        assert all(edge_id in allowed for ids in result.paths for edge_id in ids)
        verify_encoding(topo, path, narrowed, mode=EncodeMode.ECMP_SAFE, edge_ok=predicate, fib=fib)
