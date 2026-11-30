"""Tests for the topology model and loader/validator."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from helpers import make_topology
from srpce.errors import ConstraintError, TopologyError
from srpce.model import Failure, metric_attr
from srpce.model import Path as SrPath
from srpce.topology import ip_only, is_int, load_topology, topology_from_dict


def base_doc() -> dict[str, Any]:
    return {
        "name": "t",
        "nodes": [
            {"name": "a", "router_id": "10.0.0.1", "sid_index": 1},
            {"name": "b", "router_id": "10.0.0.2", "sid_index": 2},
        ],
        "links": [
            {
                "a": {"node": "a", "interface": "eth1"},
                "b": {"node": "b", "interface": "eth1"},
                "subnet": "10.1.1.0/31",
                "igp_metric": 10,
                "bandwidth_mbps": 1000,
            }
        ],
    }


def mutated(change: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    doc = copy.deepcopy(base_doc())
    change(doc)
    return doc


def second_link(doc: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    link = {
        "a": {"node": "a", "interface": "eth2"},
        "b": {"node": "b", "interface": "eth2"},
        "subnet": "10.1.2.0/31",
        "igp_metric": 10,
        "bandwidth_mbps": 1000,
    }
    link.update(overrides)
    doc["links"].append(link)
    return link


# ------------------------------------------------------------------ the example file
def test_example_topology_loads(topo):
    assert topo.name == "carrier-core-8"
    assert len(topo.nodes) == 8
    assert len(topo.links) == 12
    assert len(topo.edges) == 24
    assert topo.srlg_ids == (10, 20)
    assert topo.affinity_names == ("interplane", "lowlat", "plane-a", "plane-b")
    assert (topo.srgb_start, topo.srgb_end, topo.srgb_size) == (16000, 23999, 8000)


def test_repr_is_informative(topo):
    assert repr(topo) == "Topology(name='carrier-core-8', nodes=8, links=12, srlgs=2)"


def test_node_sid_labels(topo):
    assert topo.label("pe1") == 16001
    assert topo.label("p4") == 16014
    assert topo.node_for_label(16012) == "p2"
    assert topo.node_for_label(12345) is None


def test_adjacency_sids_are_unique_per_node_and_outside_srgb(topo):
    for name in topo.nodes:
        labels = [edge.adj_sid for edge in topo.out_edges(name)]
        assert len(labels) == len(set(labels))
        assert all(label > topo.srgb_end for label in labels)
    assert topo.edge("pe1:eth3").adj_sid == 24002
    assert topo.edge("p2:eth5").adj_sid == 24004


def test_edges_and_addresses(topo):
    edge = topo.edge("pe1:eth1")
    assert (edge.src, edge.dst, edge.dst_if) == ("pe1", "p1", "eth1")
    assert edge.src_ip == "10.10.1.0/31"
    assert edge.dst_ip == "10.10.1.1/31"
    assert ip_only(edge.dst_ip) == "10.10.1.1"
    reverse = topo.edge("p1:eth1")
    assert reverse.link_id == edge.link_id
    assert reverse.src_ip == edge.dst_ip


def test_srlg_membership(topo):
    assert topo.srlg_links(10) == frozenset({"L05", "L07"})
    assert topo.srlg_links(20) == frozenset({"L02", "L12"})
    assert topo.srlg_links(99) == frozenset()


def test_out_edges_are_deterministic(topo):
    ids = [edge.id for edge in topo.out_edges("p2")]
    assert ids == sorted(ids, key=lambda i: (topo.edge(i).dst, i))
    assert [e.dst for e in topo.edges_between("pe1", "p2")] == ["p2", "p2"]


def test_lookup_errors(topo):
    with pytest.raises(TopologyError, match="unknown node 'zz'"):
        topo.node("zz")
    with pytest.raises(TopologyError, match="unknown node 'zz'"):
        topo.out_edges("zz")
    with pytest.raises(TopologyError, match="unknown link 'Lzz'"):
        topo.link("Lzz")
    with pytest.raises(TopologyError, match="unknown edge 'zz:eth1'"):
        topo.edge("zz:eth1")
    with pytest.raises(TopologyError, match="not an endpoint"):
        topo.link("L01").edge_from("p4")


def test_link_edge_from(topo):
    link = topo.link("L01")
    assert link.edge_from("pe1") is link.forward
    assert link.edge_from("p1") is link.reverse
    assert link.edges == (link.forward, link.reverse)


def test_failure_scenario_constructors(topo):
    link = topo.failure_link("L04")
    assert link.links == {"L04"}
    assert link.label == "link:L04"
    node = topo.failure_node("p2")
    assert node.nodes == {"p2"}
    assert node.label == "node:p2"
    srlg = topo.failure_srlg(10)
    assert srlg.links == {"L05", "L07"}
    assert srlg.label == "srlg:10"
    with pytest.raises(TopologyError):
        topo.failure_link("nope")
    with pytest.raises(TopologyError):
        topo.failure_node("nope")
    with pytest.raises(TopologyError, match="unknown SRLG 5"):
        topo.failure_srlg(5)


def test_failure_blocks_edges(topo):
    failure = Failure(links=frozenset({"L01"}), nodes=frozenset({"p3"}))
    assert failure.blocks(topo.edge("pe1:eth1"))
    assert failure.blocks(topo.edge("p1:eth1"))
    assert failure.blocks(topo.edge("p3:eth2"))  # leaves the failed node
    assert failure.blocks(topo.edge("p4:eth1"))  # enters the failed node
    assert not failure.blocks(topo.edge("pe1:eth2"))
    assert not failure.is_empty
    assert Failure().is_empty
    assert Failure().label == "none"
    assert Failure(links=frozenset({"x"}), nodes=frozenset({"n"})).label == "link:x+node:n"


def test_failure_equality_ignores_the_display_name():
    assert Failure(links=frozenset({"a"}), name="x") == Failure(links=frozenset({"a"}), name="y")
    assert hash(Failure(links=frozenset({"a"}), name="x")) == hash(Failure(links=frozenset({"a"})))


def test_metric_attr_and_edge_metric(topo):
    assert metric_attr("delay") == "delay_us"
    with pytest.raises(ConstraintError, match="unknown metric"):
        metric_attr("hops")
    edge = topo.edge("p2:eth4")  # the chord
    assert (edge.metric("igp"), edge.metric("te"), edge.metric("delay")) == (25, 25, 3000)
    assert str(edge) == "p2:eth4->p4"


def test_path_properties(topo):
    edges = (topo.edge("pe1:eth2"), topo.edge("p2:eth4"), topo.edge("p4:eth4"))
    path = SrPath(edges)
    assert path.nodes == ("pe1", "p2", "p4", "pe2")
    assert (path.src, path.dst, path.hops) == ("pe1", "pe2", 3)
    assert path.cost("igp") == 10 + 25 + 10
    assert path.delay_us == 500 + 3000 + 500
    assert path.bottleneck_mbps == 100000
    assert path.link_ids == {"L02", "L09", "L11"}
    assert path.srlgs == {20}
    assert path.describe() == "pe1 -> p2 -> p4 -> pe2"
    assert SrPath(()).nodes == ()


# -------------------------------------------------------------------- loader behaviour
def test_parallel_links_get_distinct_ids_and_edges():
    doc = base_doc()
    second_link(doc)
    topo = topology_from_dict(doc)
    assert sorted(topo.links) == ["a-b", "a-b-2"]
    assert {e.id for e in topo.edges_between("a", "b")} == {"a:eth1", "a:eth2"}


def test_explicit_adjacency_sids_are_honoured_and_auto_labels_skip_them():
    doc = base_doc()
    doc["links"][0]["adj_sid"] = {"a": 24000}
    second_link(doc)
    topo = topology_from_dict(doc)
    assert topo.edge("a:eth1").adj_sid == 24000
    assert topo.edge("a:eth2").adj_sid == 24001  # 24000 is taken on node a
    assert topo.edge("b:eth1").adj_sid == 24000  # auto, independent per node


def test_adj_sid_base_is_configurable():
    doc = base_doc()
    doc["adj_sid_base"] = 30000
    assert topology_from_dict(doc).edge("a:eth1").adj_sid == 30000


def test_optional_fields_default_sensibly():
    topo = topology_from_dict(base_doc())
    edge = topo.edge("a:eth1")
    assert edge.te_metric == edge.igp_metric == 10
    assert edge.delay_us == 1
    assert edge.affinity == frozenset()
    assert edge.srlgs == frozenset()
    assert topo.node("a").role == "P"
    assert topo.node("a").msd == 8
    assert topo.node("a").site == ""


def test_load_topology_from_yaml_and_json_files(tmp_path: Path):
    yaml_file = tmp_path / "t.yaml"
    yaml_file.write_text(
        "name: y\nnodes:\n  - {name: a, router_id: 10.0.0.1, sid_index: 1}\n"
        "  - {name: b, router_id: 10.0.0.2, sid_index: 2}\nlinks:\n"
        "  - {a: {node: a, interface: eth1}, b: {node: b, interface: eth1}, subnet: 10.1.1.0/31,"
        " igp_metric: 5, bandwidth_mbps: 10}\n",
        encoding="utf-8",
    )
    assert load_topology(yaml_file).name == "y"
    json_file = tmp_path / "t.json"
    json_file.write_text(json.dumps(base_doc()), encoding="utf-8")
    assert load_topology(json_file).name == "t"


def test_load_topology_file_errors(tmp_path: Path):
    with pytest.raises(TopologyError, match="cannot read topology file"):
        load_topology(tmp_path / "missing.yaml")
    broken = tmp_path / "broken.yaml"
    broken.write_text("nodes: [unclosed", encoding="utf-8")
    with pytest.raises(TopologyError, match="invalid YAML"):
        load_topology(broken)


@pytest.mark.parametrize("document", [None, [], "text", 5])
def test_top_level_must_be_a_mapping(document):
    with pytest.raises(TopologyError, match="top-level document must be a mapping"):
        topology_from_dict(document)


def test_helpers():
    assert is_int(3)
    assert not is_int(True)
    assert not is_int(3.0)
    assert not is_int("3")
    assert ip_only("10.1.1.1/31") == "10.1.1.1"


# ------------------------------------------------------------- validation error matrix
def set_key(*path: Any, value: Any) -> Callable[[dict[str, Any]], None]:
    def apply(doc: dict[str, Any]) -> None:
        target: Any = doc
        for step in path[:-1]:
            target = target[step]
        target[path[-1]] = value

    return apply


def drop_key(*path: Any) -> Callable[[dict[str, Any]], None]:
    def apply(doc: dict[str, Any]) -> None:
        target: Any = doc
        for step in path[:-1]:
            target = target[step]
        del target[path[-1]]

    return apply


def add_node(**fields: Any) -> Callable[[dict[str, Any]], None]:
    def apply(doc: dict[str, Any]) -> None:
        node = {"name": "c", "router_id": "10.0.0.3", "sid_index": 3}
        node.update(fields)
        doc["nodes"].append(node)

    return apply


def add_link(**fields: Any) -> Callable[[dict[str, Any]], None]:
    def apply(doc: dict[str, Any]) -> None:
        second_link(doc, **fields)

    return apply


CASES: list[tuple[str, Callable[[dict[str, Any]], None], str]] = [
    ("unknown top-level key", set_key("foo", value=1), "unknown key 'foo'"),
    ("empty name", set_key("name", value="  "), "name must be a non-empty string"),
    ("srgb not a mapping", set_key("srgb", value=5), "srgb: must be a mapping"),
    ("srgb missing end", set_key("srgb", value={"start": 16000}), "missing required key 'end'"),
    (
        "srgb inverted",
        set_key("srgb", value={"start": 20000, "end": 16000}),
        "must be greater than start",
    ),
    (
        "srgb below reserved labels",
        set_key("srgb", value={"start": 5, "end": 100}),
        "must be >= 16",
    ),
    (
        "srgb unknown key",
        set_key("srgb", value={"start": 16000, "end": 17000, "x": 1}),
        "unknown key 'x'",
    ),
    ("adj_sid_base too low", set_key("adj_sid_base", value=3), "adj_sid_base must be >= 16"),
    ("nodes empty", set_key("nodes", value=[]), "nodes: must be a non-empty list"),
    ("nodes not a list", set_key("nodes", value="a,b"), "nodes: must be a non-empty list"),
    ("node not a mapping", set_key("nodes", 0, value="a"), "must be a mapping"),
    ("node bad name", set_key("nodes", 0, "name", value="1bad"), "must match"),
    ("node duplicate name", set_key("nodes", 1, "name", value="a"), "duplicate node name"),
    ("node bad router-id", set_key("nodes", 0, "router_id", value="300.1.1.1"), "not a valid IPv4"),
    (
        "node duplicate router-id",
        set_key("nodes", 1, "router_id", value="10.0.0.1"),
        "already used by a",
    ),
    ("node sid out of range", set_key("nodes", 0, "sid_index", value=9000), "sid_index must be <="),
    ("node duplicate sid", set_key("nodes", 1, "sid_index", value=1), "sid_index 1 already used"),
    ("node missing sid", drop_key("nodes", 0, "sid_index"), "missing required key 'sid_index'"),
    ("node sid bool", set_key("nodes", 0, "sid_index", value=True), "sid_index must be an integer"),
    ("node bad role", set_key("nodes", 0, "role", value="router"), "role 'router' must be one of"),
    ("node msd zero", set_key("nodes", 0, "msd", value=0), "msd must be >= 1"),
    ("node site not a string", set_key("nodes", 0, "site", value=5), "site must be a string"),
    ("node unknown key", set_key("nodes", 0, "colour", value="red"), "unknown key 'colour'"),
    ("links empty", set_key("links", value=[]), "links: must be a non-empty list"),
    ("link not a mapping", set_key("links", 0, value=3), "must be a mapping"),
    (
        "endpoint not a mapping",
        set_key("links", 0, "a", value="a:eth1"),
        "must be a mapping with 'node'",
    ),
    (
        "endpoint unknown node",
        set_key("links", 0, "b", "node", value="zz"),
        "not defined in 'nodes'",
    ),
    ("endpoint bad interface", set_key("links", 0, "a", "interface", value="1eth"), "must match"),
    ("endpoint unknown key", set_key("links", 0, "a", "vlan", value=5), "unknown key 'vlan'"),
    ("self loop", set_key("links", 0, "b", "node", value="a"), "to itself"),
    ("bad explicit id", set_key("links", 0, "id", value="bad id"), "id 'bad id' must match"),
    (
        "duplicate link id",
        lambda d: (set_key("links", 0, "id", value="X")(d), add_link(id="X")(d)),
        "duplicate link id",
    ),
    ("duplicate interface", add_link(a={"node": "a", "interface": "eth1"}), "used twice"),
    ("bad subnet", set_key("links", 0, "subnet", value="nonsense"), "not a valid IPv4 network"),
    ("subnet /29", set_key("links", 0, "subnet", value="10.1.1.0/29"), "must be a /30 or /31"),
    (
        "host bits in subnet",
        set_key("links", 0, "subnet", value="10.1.1.1/31"),
        "not a valid IPv4 network",
    ),
    ("metric zero", set_key("links", 0, "igp_metric", value=0), "igp_metric must be >= 1"),
    (
        "metric too large",
        set_key("links", 0, "igp_metric", value=16_777_215),
        "must be <= 16777214",
    ),
    ("metric bool", set_key("links", 0, "igp_metric", value=True), "igp_metric must be an integer"),
    ("metric missing", drop_key("links", 0, "igp_metric"), "missing required key 'igp_metric'"),
    ("te metric invalid", set_key("links", 0, "te_metric", value=0), "te_metric must be >= 1"),
    ("delay zero", set_key("links", 0, "delay_us", value=0), "delay_us must be >= 1"),
    (
        "bandwidth zero",
        set_key("links", 0, "bandwidth_mbps", value=0),
        "bandwidth_mbps must be >= 1",
    ),
    (
        "affinity not a list",
        set_key("links", 0, "affinity", value="red"),
        "affinity must be a list",
    ),
    ("affinity bad name", set_key("links", 0, "affinity", value=["1red"]), "affinity name '1red'"),
    ("srlg not a list", set_key("links", 0, "srlg", value=7), "srlg must be a list"),
    ("srlg bad value", set_key("links", 0, "srlg", value=[0]), "srlg value 0"),
    (
        "adj_sid not a mapping",
        set_key("links", 0, "adj_sid", value=24000),
        "adj_sid must be a mapping",
    ),
    ("adj_sid out of range", set_key("links", 0, "adj_sid", value={"a": 5}), "adj_sid.a 5"),
    ("adj_sid inside srgb", set_key("links", 0, "adj_sid", value={"a": 16500}), "inside the SRGB"),
    ("adj_sid unknown key", set_key("links", 0, "adj_sid", value={"c": 24000}), "unknown key 'c'"),
    (
        "adj_sid duplicated on a node",
        lambda d: (
            set_key("links", 0, "adj_sid", value={"a": 24000})(d),
            add_link(adj_sid={"a": 24000})(d),
        ),
        "used twice on node a",
    ),
    (
        "adjacency label space exhausted",
        lambda d: (set_key("adj_sid_base", value=1_048_575)(d), add_link()(d)),
        "adjacency SID label space exhausted",
    ),
    ("overlapping subnets", add_link(subnet="10.1.1.0/30"), "overlaps"),
    (
        "address clashes with a router-id",
        set_key("links", 0, "subnet", value="10.0.0.0/31"),
        "already used by router-id",
    ),
    ("disconnected graph", add_node(), "graph is not connected"),
]


@pytest.mark.parametrize(("label", "change", "message"), CASES, ids=[c[0] for c in CASES])
def test_validation_rejects(label, change, message):
    with pytest.raises(TopologyError, match=message):
        topology_from_dict(mutated(change))


def test_all_problems_are_reported_together():
    doc = base_doc()
    doc["nodes"][0]["router_id"] = "nope"
    doc["links"][0]["igp_metric"] = 0
    doc["links"][0]["bandwidth_mbps"] = -5
    with pytest.raises(TopologyError) as caught:
        topology_from_dict(doc, source="demo.yaml")
    text = str(caught.value)
    assert text.startswith("3 problem(s) found in demo.yaml:")
    assert "not a valid IPv4" in text
    assert "igp_metric must be >= 1" in text
    assert "bandwidth_mbps must be >= 1" in text


def test_make_topology_helper_builds_valid_graphs():
    topo = make_topology([("x", "y", 3), ("y", "z", 4, {"srlg": [1], "affinity": ["red"]})])
    assert sorted(topo.nodes) == ["x", "y", "z"]
    assert topo.srlg_links(1) == {"y-z"}
    assert topo.edge("y:eth2").te_metric == 4
