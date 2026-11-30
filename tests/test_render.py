"""Tests for text and JSON renderings."""

from __future__ import annotations

import json
import re

import yaml

from helpers import EXAMPLES, make_topology
from srpce.cspf import Constraints
from srpce.disjoint import compute_disjoint_pair
from srpce.placement import place_demands
from srpce.policy import compute_policies
from srpce.render import (
    bandwidth_label,
    constraints_dict,
    coverage_dict,
    coverage_text,
    disjoint_text,
    path_dict,
    path_text,
    pct,
    placement_dict,
    placement_text,
    policies_text,
    policy_dict,
    protection_dict,
    protection_text,
    scenario_dict,
    segment_dict,
    sid_list_dict,
    sid_list_text,
    table,
    topology_dict,
    topology_dot,
    topology_mermaid,
    topology_text,
    whatif_dict,
    whatif_text,
)
from srpce.segments import EncodeMode, adj_segment, node_segment
from srpce.services import solve_disjoint, solve_path
from srpce.spf import FibCache
from srpce.tilfa import analyze_tilfa, compute_protection
from srpce.topology import topology_from_dict
from srpce.traffic import Demand, analyze_failures


# ------------------------------------------------------------------------ helpers
def test_table_alignment():
    text = table(["name", "n"], [("alpha", 5), ("b", 1234)], align="lr")
    assert text.splitlines() == [
        "name      n",
        "-----  ----",
        "alpha     5",
        "b      1234",
    ]
    assert table(["a"], []).splitlines() == ["a", "-"]


def test_small_formatters(topo):
    assert pct(0.6475) == "64.8%"
    assert pct(1.26) == "126.0%"
    assert [bandwidth_label(v) for v in (500, 1000, 2500, 100000)] == ["500M", "1G", "2.5G", "100G"]
    assert sid_list_text([node_segment(topo, "p2"), adj_segment(topo, topo.edge("p2:eth4"))]) == (
        "[16012, 24003]"
    )
    assert sid_list_text([]) == "[]"


# ------------------------------------------------------------------------ topology
def test_topology_text(topo):
    text = topology_text(topo)
    assert text.startswith("Topology carrier-core-8: 8 nodes, 12 links (24 directed edges)")
    assert "Affinities: interplane, lowlat, plane-a, plane-b" in text
    assert re.search(r"^pe1\s+PE\s+10\.0\.0\.1\s+1\s+16001\s+8\s+West$", text, re.MULTILINE)
    assert re.search(r"^pe3\s+PE\s+10\.0\.0\.3\s+3\s+16003\s+4\s+North$", text, re.MULTILINE)
    assert re.search(
        r"^L09\s+p2:eth4\s+p4:eth3\s+10\.10\.9\.0/31\s+25\s+25\s+3000\s+100G\s+lowlat\s+-$",
        text,
        re.MULTILINE,
    )
    assert re.search(
        r"^L05\s+pe3:eth2\s+p3:eth1\s+10\.10\.5\.0/31\s+10\s+10\s+2000\s+40G\s+plane-a\s+10$",
        text,
        re.MULTILINE,
    )


def test_topology_dict(topo):
    data = topology_dict(topo)
    assert data["srgb"] == {"start": 16000, "end": 23999}
    assert len(data["nodes"]) == 8
    assert len(data["links"]) == 12
    pe1 = next(n for n in data["nodes"] if n["name"] == "pe1")
    assert pe1["label"] == 16001
    assert pe1["role"] == "PE"
    assert pe1["msd"] == 8
    l12 = next(link for link in data["links"] if link["id"] == "L12")
    assert l12["a"] == {"node": "pe1", "interface": "eth3", "adj_sid": 24002}
    assert l12["srlg"] == [20]
    assert l12["affinity"] == ["plane-a"]
    json.dumps(data)


def test_mermaid_and_dot(topo):
    mermaid = topology_mermaid(topo)
    lines = mermaid.splitlines()
    assert lines[0] == "graph LR"
    assert '  n_pe1(["pe1<br/>10.0.0.1<br/>SID 16001"])' in lines  # PE: stadium shape
    assert '  n_p1["p1<br/>10.0.0.11<br/>SID 16011"]' in lines  # P: rectangle
    assert '  n_pe3 ---|"L05: 10 / 40G / SRLG 10"| n_p3' in lines
    assert sum(1 for line in lines if "---" in line) == 12
    dot = topology_dot(topo)
    assert dot.startswith('graph "carrier-core-8" {')
    assert dot.endswith("}")
    assert '"pe1" [shape=ellipse' in dot
    assert '"p1" [shape=box' in dot
    assert '"p2" -- "p4" [label="L09\\n25 / 100G"];' in dot


def test_mermaid_sanitises_identifiers():
    topo = make_topology([("a-1", "b_2", 1)])
    assert "n_a_1" in topology_mermaid(topo)
    assert "n_b_2" in topology_mermaid(topo)


# ------------------------------------------------------------------ paths / policies
def test_path_and_segment_dicts(topo, fib):
    result = solve_path(topo, fib, "pe1", "pe3", Constraints(exclude_links=frozenset({"L02"})))
    data = result.to_dict()
    assert data["labels"] == [24002, 16003]
    assert data["forwarding_paths"] == 1
    assert data["segments"][0] == {
        "type": "adjacency",
        "node": "pe1",
        "neighbor": "p2",
        "edge": "pe1:eth3",
        "label": 24002,
    }
    assert data["segments"][1] == {"type": "node", "node": "pe3", "label": 16003}
    assert data["constraints"]["exclude_links"] == ["L02"]
    assert data["path"]["srlgs"] == [20]
    assert data["path"]["bottleneck_mbps"] == 40000
    assert segment_dict(node_segment(topo, "p1"))["type"] == "node"
    assert sid_list_dict([adj_segment(topo, topo.edge("p2:eth4"))])[0]["label"] == 24003
    assert path_dict(result.path)["hops"] == 2
    assert constraints_dict(Constraints())["max_hops"] is None
    json.dumps(data)


def test_path_text_layout(topo, fib):
    result = solve_path(topo, fib, "pe1", "pe2", Constraints(metric="delay"))
    text = path_text(
        result.path,
        result.segments,
        metric="delay",
        mode=EncodeMode.EXACT,
        heading="best:",
        indent="  ",
    )
    assert text.splitlines()[0] == "  best:"
    assert "  pe1 -> p2 -> p4 -> pe2" in text
    assert "cost 4000 (delay); igp 45, delay 4000us, 3 hops, bottleneck 100G" in text
    assert "segment list (exact, 3 label(s)): [16012, 16014, 16002]" in text
    assert "    3. node pe2 (16002)" in text


def test_disjoint_text_optimal_and_bounded(topo, fib):
    optimal = solve_disjoint(topo, fib, "pe1", "pe2", "srlg", Constraints())
    text = disjoint_text(
        optimal.pair, optimal.primary_segments, optimal.secondary_segments, optimal.mode
    )
    assert text.splitlines()[0] == "srlg-disjoint pair, total igp cost 95 (optimal)"
    assert "primary:" in text
    assert "secondary:" in text
    trap = make_topology(
        [
            ("S", "A", 1),
            ("A", "B", 1),
            ("B", "T", 1),
            ("S", "C", 1),
            ("C", "B", 1),
            ("A", "D", 1),
            ("D", "T", 1),
            ("S", "T", 10),
        ]
    )
    bounded = compute_disjoint_pair(trap, "S", "T", "link", max_candidates=1)
    primary = solve_path(trap, FibCache(trap), "S", "T", Constraints())
    text = disjoint_text(bounded, primary.segments, primary.segments, EncodeMode.EXACT)
    assert "best of 1 candidates (bounded)" in text
    json.dumps(optimal.to_dict())


def test_policy_renderings(topo, intents):
    policies = compute_policies(topo, intents)
    text = policies_text(policies)
    assert (
        "policy PE1-PE2-LOWLAT  pe1 -> pe2  color 100  bsid 30000  reserved bandwidth 10G" in text
    )
    assert "[200] primary      delay=4000   pe1 -> p2 -> p4 -> pe2" in text
    assert "labels [16012, 16014, 16002]" in text
    assert "reserved bandwidth none" in text  # best-effort policies reserve nothing
    assert "(ecmp-safe: every equal-cost path)" in text
    data = policy_dict(topo, policies[0])
    assert data["endpoint_address"] == "10.0.0.2"
    assert data["binding_sid"] == 30000
    assert [c["preference"] for c in data["candidate_paths"]] == [200, 100, 50]
    assert data["candidate_paths"][2]["encode_mode"] == "ecmp-safe"
    assert data["candidate_paths"][0]["labels"] == [16012, 16014, 16002]
    json.dumps(data)


# ----------------------------------------------------------------------- TI-LFA
def test_coverage_renderings(topo, fib):
    report = analyze_tilfa(topo, "link", fib=fib)
    text = coverage_text(topo, report)
    assert text.startswith("TI-LFA link-protection analysis: carrier-core-8")
    assert "triples : 62" in text
    assert "coverage                                   : 100.0%" in text
    assert "1 label: 44, 2 labels: 6  (avg 1.12, max 2)" in text
    assert "adjacency: 4, distant-pq: 6, ecmp: 12, pq-node: 40" in text
    assert "MSD violations                             : 0" in text
    detailed = coverage_text(topo, report, detail=True)
    assert "plr" in detailed
    assert "protected edge" in detailed
    assert "(ecmp)" in detailed
    assert "pe1:eth2" in detailed
    assert "24002" in detailed
    data = coverage_dict(topo, report)
    assert data["coverage_pct"] == 100.0
    assert "protections" not in data
    assert data["depth_histogram"] == {"1": 44, "2": 6}
    full = coverage_dict(topo, report, detail=True)
    assert len(full["protections"]) == 62
    json.dumps(full)


def test_coverage_text_flags_gaps():
    chain = make_topology([("a", "b", 1), ("b", "c", 1)], msd={"a": 1})
    report = analyze_tilfa(chain, "link")
    text = coverage_text(chain, report)
    assert "coverage                                   : 0.0%" in text
    assert "! unprotected: a a:eth1 -> b" in text
    assert "unreachable" in text

    document = yaml.safe_load((EXAMPLES / "backbone.yaml").read_text(encoding="utf-8"))
    for node in document["nodes"]:
        node["msd"] = 1
    tight = topology_from_dict(document)
    msd_text = coverage_text(tight, analyze_tilfa(tight, "link"))
    assert "! MSD exceeded:" in msd_text
    assert "needs 2 labels (limit 1)" in msd_text
    assert coverage_dict(tight, analyze_tilfa(tight, "link"))["msd_violations"]


def test_protection_text_variants(topo, fib):
    repair = compute_protection(topo, fib, "pe1", topo.edge("pe1:eth2"), "pe3", "link")
    assert repair is not None
    text = protection_text(topo, repair)
    assert "PLR pe1, protected link L02 (pe1:eth2->p2), destination pe3, link protection" in text
    assert "post-convergence path pe1->p2->pe3 (cost 25, +5)" in text
    assert "repair list (adjacency, 1 label(s)): [24002]" in text
    assert "1. adj pe1->p2 via eth3 (24002)" in text
    assert "followed by the original destination node SID" in text
    ecmp = compute_protection(topo, fib, "pe1", topo.edge("pe1:eth1"), "pe2", "link")
    assert ecmp is not None
    assert "protected by ECMP alternative next hop(s): pe1:eth2" in protection_text(topo, ecmp)
    chain = make_topology([("a", "b", 1), ("b", "c", 1)])
    gap = compute_protection(chain, FibCache(chain), "b", chain.edge("b:eth2"), "c")
    assert gap is not None
    assert "UNPROTECTED: c is unreachable" in protection_text(chain, gap)
    entry = protection_dict(topo, repair)
    assert entry["protected_link"] == "L02"
    assert entry["repair_labels"] == [24002]
    assert entry["stretch"] == 5
    assert entry["status"] == "repair"


# ----------------------------------------------------------------------- what-if
def test_whatif_renderings(topo, fib, demands):
    report = analyze_failures(topo, demands, fib=fib)
    text = whatif_text(topo, report)
    lines = text.splitlines()
    assert lines[0] == "Failure what-if analysis: carrier-core-8 (threshold 80.0%)"
    assert lines[1] == "Baseline: max utilisation 64.8% on p2:eth3->pe3; 0 link(s) above threshold"
    assert "link:L04" in lines[5]
    assert "126.0%" in lines[5]
    assert lines[-1].startswith(
        "15 of 22 scenarios violate the 80.0% threshold; worst: link:L04 at 126.0%"
    )
    top = whatif_text(topo, report, top=3)
    assert "... 19 more scenario(s) not shown" in top
    data = whatif_dict(topo, report)
    assert data["violations"] == 15
    assert data["worst"] == "link:L04"
    assert len(data["scenarios"]) == 22
    single = scenario_dict(topo, report.scenarios[0])
    assert set(single) >= {"name", "max_utilization", "overloaded", "top_links", "violated"}
    json.dumps(data)


def test_whatif_text_without_scenarios(topo, fib, demands):
    report = analyze_failures(topo, demands, kinds=[], fib=fib)
    assert report.worst is None
    text = whatif_text(topo, report)
    assert text.endswith("0 of 0 scenarios violate the 80.0% threshold")
    assert whatif_dict(topo, report)["worst"] is None


# --------------------------------------------------------------------- placement
def test_placement_renderings(topo, fib, demands):
    result = place_demands(topo, demands, max_util=0.6, fib=fib)
    text = placement_text(topo, result)
    assert (
        text.splitlines()[0] == "Bandwidth-aware placement: carrier-core-8 (target 60.0% per link)"
    )
    assert "before: max utilisation 64.8%, 2 link(s) above target" in text
    assert "after : max utilisation 55.1%, 0 link(s) above target" in text
    assert "steered demands / SR policies: 1" in text
    assert "steering: d01 -> pe1-to-pe2-100" in text
    assert "could not relieve" not in text
    data = placement_dict(topo, result)
    assert data["improved"]
    assert data["steering"] == {"d01": "pe1-to-pe2-100"}
    assert data["unresolved"] == []
    assert len(data["policies"]) == 1
    json.dumps(data)


def test_placement_text_reports_unresolved_links():
    topo = make_topology(
        [
            ("S", "X", 1, {"bandwidth_mbps": 100}),
            ("X", "T", 1, {"bandwidth_mbps": 100}),
        ]
    )
    result = place_demands(topo, [Demand("d", "S", "T", 95.0)], max_util=0.5)
    text = placement_text(topo, result)
    assert "steered demands / SR policies: 0" in text
    assert "could not relieve: S:eth1->X, X:eth2->T (add capacity or relax the target)" in text
    assert placement_dict(topo, result)["unresolved"] == ["S:eth1->X", "X:eth2->T"]


def test_everything_is_json_serialisable(topo, fib, demands, intents):
    for policy in compute_policies(topo, intents):
        json.dumps(policy_dict(topo, policy))
    json.dumps(whatif_dict(topo, analyze_failures(topo, demands, fib=fib)))
