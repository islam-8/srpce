"""Tests for policy intents, candidate paths and sequential bandwidth admission."""

from __future__ import annotations

from pathlib import Path

import pytest

from helpers import make_topology
from srpce.cspf import Constraints
from srpce.disjoint import are_disjoint
from srpce.errors import ConstraintError, NoPathError
from srpce.policy import (
    PREF_BACKUP,
    PREF_FALLBACK,
    PREF_PRIMARY,
    PolicyIntent,
    compute_policies,
    compute_policy,
    intents_from_data,
    load_intents,
)
from srpce.segments import EncodeMode


def intent(**overrides):
    data = {"name": "P1", "headend": "pe1", "endpoint": "pe2", "color": 100}
    data.update(overrides)
    return data


# ------------------------------------------------------------------------ parsing
def test_example_intents_parse(intents):
    assert [i.name for i in intents] == [
        "PE1-PE2-LOWLAT",
        "PE2-PE1-PLANE-B",
        "PE3-PE4-AVOID-SRLG10",
        "PE1-PE3-AVOID-L02",
        "PE1-PE4-VIA-P2",
        "PE1-PE2-BEST-EFFORT",
    ]
    lowlat = intents[0]
    assert lowlat.disjoint == "srlg"
    assert lowlat.fallback_igp
    assert lowlat.bandwidth_mbps == 10000.0
    assert lowlat.constraints.metric == "delay"
    assert lowlat.constraints.max_delay_us == 7000
    assert lowlat.constraints.bandwidth_mbps == 10000.0  # hoisted into the constraints
    assert intents[5].encode is EncodeMode.ECMP_SAFE


def test_bare_list_and_defaults():
    (parsed,) = intents_from_data([intent()])
    assert parsed == PolicyIntent(name="P1", headend="pe1", endpoint="pe2", color=100)
    assert parsed.disjoint == "none"
    assert not parsed.fallback_igp
    assert parsed.encode is EncodeMode.EXACT
    assert parsed.binding_sid is None


def test_disjoint_aliases_and_bandwidth_in_constraints():
    assert intents_from_data([intent(disjoint=None)])[0].disjoint == "none"
    assert intents_from_data([intent(disjoint=False)])[0].disjoint == "none"
    parsed = intents_from_data([intent(constraints={"bandwidth_mbps": 250})])[0]
    assert parsed.bandwidth_mbps == 250.0
    assert parsed.constraints.bandwidth_mbps == 250.0


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ({"policies": [intent()], "extra": 1}, "unknown top-level key"),
        ({"policies": []}, "non-empty list"),
        ({"nope": []}, "unknown top-level key"),
        ({}, "non-empty list"),
        ("text", "non-empty list"),
        ([5], "must be a mapping"),
        ([intent(colour=5)], "unknown key"),
        ([{"headend": "a", "endpoint": "b", "color": 1}], "missing required key 'name'"),
        ([intent(name="1bad")], "must match"),
        ([intent(name=5)], "must match"),
        ([intent(color=0)], "color must be an integer"),
        ([intent(color=True)], "color must be an integer"),
        ([intent(color="red")], "color must be an integer"),
        ([intent(headend=5)], "headend must be a node name"),
        ([intent(constraints=["x"])], "constraints must be a mapping"),
        ([intent(constraints={"colour": 1})], "unknown constraint"),
        (
            [intent(bandwidth_mbps=5, constraints={"bandwidth_mbps": 5})],
            "specify bandwidth_mbps once",
        ),
        ([intent(bandwidth_mbps=-1)], "bandwidth_mbps must be a number"),
        ([intent(bandwidth_mbps=True)], "bandwidth_mbps must be a number"),
        ([intent(disjoint="fibre")], "disjoint must be one of"),
        ([intent(fallback_igp="yes")], "fallback_igp must be true or false"),
        ([intent(encode="fast")], "encode must be one of"),
        ([intent(binding_sid=5)], "binding_sid must be an integer"),
        ([intent(binding_sid="x")], "binding_sid must be an integer"),
    ],
)
def test_intent_validation(document, message):
    with pytest.raises(ConstraintError, match=message):
        intents_from_data(document)


def test_load_intents_file_errors(tmp_path: Path):
    with pytest.raises(ConstraintError, match="cannot read intents file"):
        load_intents(tmp_path / "missing.yaml")
    broken = tmp_path / "broken.yaml"
    broken.write_text("policies: [unclosed", encoding="utf-8")
    with pytest.raises(ConstraintError, match="invalid YAML"):
        load_intents(broken)
    good = tmp_path / "good.yaml"
    good.write_text(
        "policies:\n  - {name: A, headend: pe1, endpoint: pe2, color: 1}\n", encoding="utf-8"
    )
    assert load_intents(good)[0].name == "A"


# ------------------------------------------------------------------ computed policies
def test_example_policies_are_pinned(topo, intents):
    policies = {p.name: p for p in compute_policies(topo, intents)}
    assert [p.binding_sid for p in policies.values()] == [30000, 30001, 30002, 30003, 30004, 30005]

    lowlat = policies["PE1-PE2-LOWLAT"]
    assert [(c.preference, c.name, c.labels) for c in lowlat.candidates] == [
        (PREF_PRIMARY, "primary", [16012, 16014, 16002]),
        (PREF_BACKUP, "backup", [16011, 16003, 16002]),
        (PREF_FALLBACK, "igp-fallback", [16002]),
    ]
    assert lowlat.primary.cost == 4000
    assert lowlat.candidates[1].cost == 6000
    assert lowlat.max_depth == 3
    assert are_disjoint(lowlat.candidates[0].path, lowlat.candidates[1].path, "srlg")

    assert policies["PE2-PE1-PLANE-B"].primary.labels == [16011, 16001]
    assert policies["PE3-PE4-AVOID-SRLG10"].primary.labels == [16011, 16004]
    assert policies["PE1-PE3-AVOID-L02"].primary.labels == [24002, 16003]  # adjacency SID of L12
    assert policies["PE1-PE3-AVOID-L02"].primary.segments[0].kind == "adjacency"
    assert policies["PE1-PE4-VIA-P2"].primary.labels == [16012, 16004]
    best_effort = policies["PE1-PE2-BEST-EFFORT"]
    assert best_effort.primary.labels == [16002]
    assert len(best_effort.candidates) == 1


def test_compute_policy_standalone(topo):
    parsed = intents_from_data([intent(constraints={"metric": "delay"})])[0]
    policy = compute_policy(topo, parsed, binding_sid=4242)
    assert policy.binding_sid == 4242
    assert policy.primary.path.nodes == ("pe1", "p2", "p4", "pe2")


def test_unknown_nodes_are_rejected(topo):
    with pytest.raises(ConstraintError, match="unknown node 'ghost'"):
        compute_policies(topo, intents_from_data([intent(headend="ghost")]))


@pytest.mark.parametrize(
    "overrides",
    [
        {"encode": "ecmp-safe", "constraints": {"metric": "delay"}},
        {"encode": "ecmp-safe", "constraints": {"via": ["p2"]}},
        {"encode": "ecmp-safe", "constraints": {"max_hops": 6}},
    ],
)
def test_ecmp_safe_encoding_is_restricted(topo, overrides):
    with pytest.raises(ConstraintError, match="encode=ecmp-safe requires"):
        compute_policies(topo, intents_from_data([intent(**overrides)]))


def test_infeasible_intent_raises(topo):
    with pytest.raises(NoPathError):
        compute_policies(topo, intents_from_data([intent(constraints={"max_hops": 1})]))


# ------------------------------------------------------------- admission and bindings
TRIANGLE = [("A", "B", 1), ("A", "C", 2), ("C", "B", 2)]


def triangle_intents(count: int):
    return intents_from_data(
        [
            {
                "name": f"P{i}",
                "headend": "A",
                "endpoint": "B",
                "color": i + 1,
                "bandwidth_mbps": 700,
            }
            for i in range(count)
        ]
    )


def test_bandwidth_is_reserved_so_later_policies_detour():
    topo = make_topology(TRIANGLE)
    first, second = compute_policies(topo, triangle_intents(2))
    assert first.primary.path.nodes == ("A", "B")
    assert second.primary.path.nodes == ("A", "C", "B")  # the direct link has only 300 left
    with pytest.raises(NoPathError):
        compute_policies(topo, triangle_intents(3))  # 300 + 300 left: no room for a third 700


def test_zero_bandwidth_policies_do_not_reserve_anything():
    topo = make_topology(TRIANGLE)
    intents = intents_from_data(
        [{"name": f"P{i}", "headend": "A", "endpoint": "B", "color": i + 1} for i in range(4)]
    )
    assert all(p.primary.path.nodes == ("A", "B") for p in compute_policies(topo, intents))


def test_binding_sid_allocation_skips_explicit_values(topo):
    intents = intents_from_data(
        [
            intent(name="A1", color=1),
            intent(name="A2", color=2, binding_sid=30001),
            intent(name="A3", color=3),
        ]
    )
    sids = {p.name: p.binding_sid for p in compute_policies(topo, intents)}
    assert sids == {"A1": 30000, "A2": 30001, "A3": 30002}
    shifted = compute_policies(topo, intents, bsid_base=100)
    assert [p.binding_sid for p in shifted] == [100, 30001, 101]


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        ([intent(name="X", color=1), intent(name="X", color=2)], "duplicate policy name"),
        (
            [intent(name="X", color=1), intent(name="Y", color=1)],
            "same \\(headend, endpoint, color\\)",
        ),
        (
            [
                intent(name="X", color=1, binding_sid=500),
                intent(name="Y", color=2, binding_sid=500),
            ],
            "same explicit binding SID",
        ),
    ],
)
def test_collisions_are_rejected(topo, entries, message):
    with pytest.raises(ConstraintError, match=message):
        compute_policies(topo, intents_from_data(entries))


def test_constraints_object_is_not_mutated(topo):
    parsed = intents_from_data([intent(bandwidth_mbps=100)])[0]
    before = parsed.constraints
    compute_policies(topo, [parsed])
    assert parsed.constraints == before == Constraints(bandwidth_mbps=100.0)
