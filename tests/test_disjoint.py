"""Tests for optimal disjoint path pairs (link, node and SRLG)."""

from __future__ import annotations

import pytest

from helpers import brute_force_best_pair, disjoint_by_definition, make_topology, random_topology
from srpce.cspf import Constraints, best_path, compute_path, make_edge_filter
from srpce.disjoint import (
    DISJOINT_MODES,
    are_disjoint,
    cheaper_first,
    compute_disjoint_pair,
    shared_risk_failure,
)
from srpce.errors import ConstraintError, NoPathError

TRAP = [
    ("S", "A", 1),
    ("A", "B", 1),
    ("B", "T", 1),
    ("S", "C", 1),
    ("C", "B", 1),
    ("A", "D", 1),
    ("D", "T", 1),
]


# --------------------------------------------------------------------- the example network
def test_example_pairs(topo):
    link = compute_disjoint_pair(topo, "pe1", "pe2", "link")
    assert (link.total_cost, link.optimal) == (80, True)
    assert {link.primary.nodes, link.secondary.nodes} == {
        ("pe1", "p1", "pe4", "p4", "pe2"),
        ("pe1", "p2", "pe3", "p3", "pe2"),
    }
    node = compute_disjoint_pair(topo, "pe1", "pe2", "node")
    assert node.total_cost == 80
    srlg = compute_disjoint_pair(topo, "pe1", "pe2", "srlg")
    assert srlg.total_cost == 95  # SRLG 10 forbids pairing the two planes
    assert srlg.primary.cost() == 40
    assert srlg.secondary.cost() == 55
    assert are_disjoint(srlg.primary, srlg.secondary, "srlg")
    assert not are_disjoint(link.primary, link.secondary, "srlg")  # both use a SRLG-10 link


def test_delay_constrained_srlg_pair(topo):
    pair = compute_disjoint_pair(
        topo, "pe1", "pe2", "srlg", Constraints(metric="delay", max_delay_us=7000)
    )
    assert pair.metric == "delay"
    assert pair.primary.nodes == ("pe1", "p2", "p4", "pe2")  # the chord
    assert pair.secondary.nodes == ("pe1", "p1", "p2", "pe3", "p3", "pe2")
    assert pair.total_cost == 10000


def test_primary_is_the_cheaper_path(topo):
    for mode in DISJOINT_MODES:
        pair = compute_disjoint_pair(topo, "pe1", "pe2", mode)
        assert pair.primary.cost() <= pair.secondary.cost()


def test_pair_honours_edge_constraints(topo):
    pair = compute_disjoint_pair(
        topo, "pe1", "pe2", "link", Constraints(exclude_nodes=frozenset({"pe3"}))
    )
    assert all("pe3" not in p.nodes for p in (pair.primary, pair.secondary))
    assert pair.total_cost == 95  # the chord is needed once pe3 is unavailable
    # Excluding p3 leaves pe2 with a single link (L11): no link-disjoint pair can exist.
    with pytest.raises(NoPathError):
        compute_disjoint_pair(
            topo, "pe1", "pe2", "link", Constraints(exclude_nodes=frozenset({"p3"}))
        )


# ---------------------------------------------------------------------- trap topology
def test_naive_prune_and_retry_fails_on_the_trap_topology_but_we_succeed():
    topo = make_topology(TRAP)
    shortest = compute_path(topo, "S", "T")
    assert shortest.nodes == ("S", "A", "B", "T")
    naive_secondary = best_path(
        topo,
        "S",
        "T",
        Constraints(),
        make_edge_filter(Constraints()),
        failure=shared_risk_failure(topo, shortest, "link"),
    )
    assert naive_secondary is None  # deleting the shortest path disconnects S from T

    pair = compute_disjoint_pair(topo, "S", "T", "link")
    assert pair.optimal
    assert pair.total_cost == 6
    assert {pair.primary.nodes, pair.secondary.nodes} == {
        ("S", "A", "D", "T"),
        ("S", "C", "B", "T"),
    }
    assert compute_disjoint_pair(topo, "S", "T", "node").total_cost == 6


def test_candidate_cap_marks_the_result_as_bounded():
    topo = make_topology([*TRAP, ("S", "T", 10)])
    bounded = compute_disjoint_pair(topo, "S", "T", "link", max_candidates=1)
    assert bounded.total_cost == 13
    assert not bounded.optimal
    assert bounded.candidates_examined == 1
    exact = compute_disjoint_pair(topo, "S", "T", "link")
    assert exact.total_cost == 6
    assert exact.optimal


def test_cap_without_any_pair_raises():
    topo = make_topology(TRAP)
    with pytest.raises(NoPathError):
        compute_disjoint_pair(topo, "S", "T", "link", max_candidates=1)


# ---------------------------------------------------------------- mode differences
def test_node_disjoint_is_stricter_than_link_disjoint():
    topo = make_topology([("S", "M", 1), ("S", "M", 1), ("M", "T", 1), ("M", "T", 1)])
    link = compute_disjoint_pair(topo, "S", "T", "link")
    assert link.total_cost == 4  # two parallel-link paths sharing only the node M
    with pytest.raises(NoPathError, match="node-disjoint"):
        compute_disjoint_pair(topo, "S", "T", "node")


def test_srlg_disjoint_is_stricter_than_link_disjoint():
    topo = make_topology(
        [
            ("S", "A", 1, {"srlg": [1]}),
            ("A", "T", 1),
            ("S", "B", 1, {"srlg": [1]}),
            ("B", "T", 1),
        ]
    )
    assert compute_disjoint_pair(topo, "S", "T", "link").total_cost == 4
    with pytest.raises(NoPathError, match="srlg-disjoint"):
        compute_disjoint_pair(topo, "S", "T", "srlg")


def test_direct_parallel_links_are_node_disjoint():
    topo = make_topology([("a", "b", 3), ("a", "b", 4)])
    pair = compute_disjoint_pair(topo, "a", "b", "node")
    assert pair.total_cost == 7


def test_bridge_admits_no_pair():
    topo = make_topology([("a", "b", 1), ("b", "c", 1)])
    for mode in DISJOINT_MODES:
        with pytest.raises(NoPathError):
            compute_disjoint_pair(topo, "a", "c", mode)


def test_path_level_limits_apply_to_both_paths(topo):
    with pytest.raises(NoPathError):
        compute_disjoint_pair(topo, "pe1", "pe2", "link", Constraints(max_hops=3))
    with pytest.raises(NoPathError):
        compute_disjoint_pair(topo, "pe1", "pe2", "link", Constraints(max_cost=39))
    assert (
        compute_disjoint_pair(topo, "pe1", "pe2", "link", Constraints(max_cost=40)).total_cost == 80
    )
    with pytest.raises(NoPathError):
        compute_disjoint_pair(
            topo, "pe1", "pe2", "link", Constraints(metric="delay", max_delay_us=4500)
        )


def test_request_errors(topo):
    with pytest.raises(ConstraintError, match="unknown disjointness mode"):
        compute_disjoint_pair(topo, "pe1", "pe2", "fibre")
    with pytest.raises(ConstraintError, match="via"):
        compute_disjoint_pair(topo, "pe1", "pe2", "link", Constraints(via=("p1",)))
    with pytest.raises(ConstraintError):
        compute_disjoint_pair(topo, "pe1", "pe1", "link")
    path = compute_path(topo, "pe1", "pe2")
    with pytest.raises(ConstraintError, match="unknown disjointness mode"):
        shared_risk_failure(topo, path, "fibre")
    with pytest.raises(ConstraintError, match="unknown disjointness mode"):
        are_disjoint(path, path, "fibre")


def test_are_disjoint_in_every_mode(topo):
    top = compute_path(topo, "pe1", "pe2", Constraints(include_any=frozenset({"plane-a"})))
    bottom = compute_path(topo, "pe1", "pe2", Constraints(include_any=frozenset({"plane-b"})))
    chord = compute_path(topo, "pe1", "pe2", Constraints(metric="delay"))
    # Top and bottom share no link or node, but L05 and L07 sit in the same duct (SRLG 10).
    assert are_disjoint(top, bottom, "link")
    assert are_disjoint(top, bottom, "node")
    assert not are_disjoint(top, bottom, "srlg")
    # The chord path reuses L11 from the bottom path and node p2 / link L02 from the top path.
    assert not are_disjoint(chord, bottom, "link")
    assert not are_disjoint(chord, top, "link")
    assert not are_disjoint(top, top, "link")
    # Same transit node, different links: link-disjoint but not node-disjoint.
    other = make_topology([("S", "M", 1), ("S", "M", 1), ("M", "T", 1), ("M", "T", 1)])
    first = compute_path(other, "S", "T")
    second = compute_path(other, "S", "T", Constraints(exclude_links=frozenset(first.link_ids)))
    assert are_disjoint(first, second, "link")
    assert not are_disjoint(first, second, "node")


def test_cheaper_first_orders_by_cost_then_edge_ids(topo):
    cheap = compute_path(topo, "pe1", "pe2")
    dear = compute_path(topo, "pe1", "pe2", Constraints(metric="delay"))  # igp 45
    assert cheaper_first(cheap, dear, "igp") == (cheap, dear)
    assert cheaper_first(dear, cheap, "igp") == (cheap, dear)
    assert cheaper_first(dear, cheap, "delay") == (dear, cheap)
    tie_a = compute_path(topo, "pe1", "pe2", Constraints(include_any=frozenset({"plane-a"})))
    tie_b = compute_path(topo, "pe1", "pe2", Constraints(include_any=frozenset({"plane-b"})))
    assert tie_a.cost() == tie_b.cost()
    assert cheaper_first(tie_a, tie_b, "igp") == cheaper_first(tie_b, tie_a, "igp")


def test_shared_risk_failure_contents(topo):
    path = compute_path(topo, "pe1", "pe2", Constraints(include_any=frozenset({"plane-b"})))
    link = shared_risk_failure(topo, path, "link")
    assert link.links == path.link_ids
    assert not link.nodes
    node = shared_risk_failure(topo, path, "node")
    assert node.nodes == {"p1", "pe4", "p4"}
    assert node.links == path.link_ids
    srlg = shared_risk_failure(topo, path, "srlg")
    assert {"L05", "L07"} <= srlg.links  # the whole SRLG 10, not just the member on the path


# -------------------------------------------------------- randomised oracle comparison
@pytest.mark.parametrize("mode", DISJOINT_MODES)
@pytest.mark.parametrize("seed", range(40))
def test_pair_cost_equals_brute_force_optimum(seed, mode):
    topo = random_topology(seed, nodes=6, extra=3 + seed % 4, parallel=seed % 2 == 0, srlgs=2)
    names = sorted(topo.nodes)
    src, dst = names[0], names[-1]
    expected = brute_force_best_pair(topo, src, dst, mode)
    if expected is None:
        with pytest.raises(NoPathError):
            compute_disjoint_pair(topo, src, dst, mode, max_candidates=100_000)
        return
    pair = compute_disjoint_pair(topo, src, dst, mode, max_candidates=100_000)
    assert pair.optimal
    assert pair.total_cost == expected
    assert disjoint_by_definition(pair.primary.edges, pair.secondary.edges, mode)
    assert pair.primary.cost() <= pair.secondary.cost()


@pytest.mark.parametrize("seed", range(15))
def test_delay_metric_pairs_match_brute_force(seed):
    topo = random_topology(seed + 100, nodes=6, extra=4, srlgs=1)
    names = sorted(topo.nodes)
    src, dst = names[0], names[-1]
    expected = brute_force_best_pair(topo, src, dst, "srlg", metric="delay")
    constraints = Constraints(metric="delay")
    if expected is None:
        with pytest.raises(NoPathError):
            compute_disjoint_pair(topo, src, dst, "srlg", constraints, max_candidates=100_000)
    else:
        pair = compute_disjoint_pair(topo, src, dst, "srlg", constraints, max_candidates=100_000)
        assert pair.total_cost == expected
