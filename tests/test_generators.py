"""Tests for the FRR and IOS-XR configuration generators."""

from __future__ import annotations

import random
import re
from pathlib import Path

import pytest
import yaml

from helpers import make_topology
from srpce.errors import GenerationError, TopologyError
from srpce.generators import POLICY_TARGETS, frr, iosxr, render_policy_configs, write_files
from srpce.generators.common import (
    isis_net,
    isis_system_id,
    policies_for_headend,
    policy_context,
    render_template,
)
from srpce.policy import compute_policies

GOLDEN = Path(__file__).parent / "data"


@pytest.fixture(scope="module")
def policies(topo, intents):
    return compute_policies(topo, intents)


def lines_matching(text: str, pattern: str) -> list[str]:
    return re.findall(pattern, text, flags=re.MULTILINE)


# ------------------------------------------------------------------- helpers
def test_isis_system_id_and_net():
    assert isis_system_id("10.0.0.11") == "0100.0000.0011"
    assert isis_system_id("192.168.100.255") == "1921.6810.0255"
    assert isis_net("10.0.0.1", "49.0001") == "49.0001.0100.0000.0001.00"


def test_isis_system_ids_are_unique_for_unique_router_ids():
    rng = random.Random(7)
    addresses = {
        f"{rng.randint(1, 223)}.{rng.randint(0, 255)}.{rng.randint(0, 255)}.{rng.randint(0, 255)}"
        for _ in range(2000)
    }
    assert len({isis_system_id(a) for a in addresses}) == len(addresses)


def test_policies_for_headend_are_sorted(policies):
    assert [p.name for p in policies_for_headend(policies, "pe1")] == [
        "PE1-PE2-BEST-EFFORT",
        "PE1-PE2-LOWLAT",
        "PE1-PE3-AVOID-L02",
        "PE1-PE4-VIA-P2",
    ]
    assert policies_for_headend(policies, "p1") == []


def test_policy_context(topo, policies):
    lowlat = next(p for p in policies if p.name == "PE1-PE2-LOWLAT")
    context = policy_context(topo, lowlat)
    assert (context["color"], context["bsid"], context["endpoint_ip"]) == (100, 30000, "10.0.0.2")
    primary = context["candidates"][0]
    assert primary["segment_list"] == "PE1-PE2-LOWLAT-primary"
    assert [(h["index"], h["label"]) for h in primary["hops"]] == [
        (10, 16012),
        (20, 16014),
        (30, 16002),
    ]
    assert context["bandwidth_mbps"] == "10000"
    fallback = context["candidates"][2]
    assert "ecmp-safe" in fallback["comment"]
    adjacency = policy_context(topo, next(p for p in policies if p.name == "PE1-PE3-AVOID-L02"))
    assert adjacency["candidates"][0]["hops"][0]["comment"] == "adjacency SID pe1->p2"


def test_templates_are_strict():
    with pytest.raises(GenerationError, match="failed to render"):
        render_template("frr_node.conf.j2", {})


# ------------------------------------------------------------------------ FRR
def test_underlay_of_a_p_router(topo):
    files = frr.render_node(topo, "p2")
    conf = files["frr.conf"]
    assert set(files) == set(frr.FRR_FILES)
    assert "hostname p2" in conf
    assert "router isis CORE" in conf
    assert "net 49.0001.0100.0000.0012.00" in conf
    assert "segment-routing prefix 10.0.0.12/32 index 12" in conf
    assert "segment-routing global-block 16000 23999" in conf
    assert "segment-routing node-msd 8" in conf
    assert len(lines_matching(conf, r"^ isis fast-reroute ti-lfa$")) == 5  # p2 has five links
    assert len(lines_matching(conf, r"^mpls lsp .*$")) == 5
    assert "mpls lsp 24003 10.10.9.1 implicit-null" in conf  # chord adjacency SID towards p4
    assert " isis metric 25" in conf
    assert " ip address 10.10.9.0/31" in conf
    assert " description L09 to p4:eth3" in conf
    assert "traffic-eng" not in conf


def test_underlay_of_a_head_end_embeds_its_policies(topo, policies):
    conf = frr.render_node(topo, "pe1", policies)["frr.conf"]
    assert conf.count("  policy color ") == 4
    assert "  policy color 100 endpoint 10.0.0.2" in conf
    assert "   name PE1-PE2-LOWLAT" in conf
    assert "   binding-sid 30000" in conf
    assert (
        "   candidate-path preference 200 name primary explicit segment-list PE1-PE2-LOWLAT-primary"
        in conf
    )
    assert "   index 10 mpls label 16012" in conf
    assert frr.render_policies(topo, policies, "pe1") in conf
    assert "traffic-eng" not in frr.render_node(topo, "pe1")["frr.conf"]  # policies are opt-in
    assert "traffic-eng" not in frr.render_node(topo, "p4", policies)["frr.conf"]


def test_policy_block_only_for_hosts(topo, policies):
    assert frr.render_policies(topo, policies, "p4") == ""
    with pytest.raises(TopologyError):
        frr.render_policies(topo, policies, "ghost")


def test_static_files(topo):
    files = frr.render_node(topo, "pe1")
    assert files["vtysh.conf"] == "service integrated-vtysh-config\n"
    daemons = files["daemons"]
    assert "isisd=yes" in daemons
    assert "pathd=yes" in daemons
    assert "bgpd=no" in daemons
    assert 'pathd_options="  -A 127.0.0.1"' in daemons
    assert "vtysh_enable=yes" in daemons


def test_options_change_the_output(topo):
    default = frr.render_node(topo, "pe1")["frr.conf"]
    assert "isis hello-interval 1" in default
    assert "isis hello-multiplier 3" in default
    off = frr.render_node(topo, "pe1", options=frr.FrrOptions(ti_lfa=False))["frr.conf"]
    assert "fast-reroute" not in off
    node = frr.render_node(topo, "pe1", options=frr.FrrOptions(node_protection=True))["frr.conf"]
    assert node.count(" isis fast-reroute ti-lfa node-protection") == 3
    custom = frr.render_node(
        topo,
        "pe1",
        options=frr.FrrOptions(
            isis_instance="NET1", area="49.0002", hello_interval=3, hello_multiplier=4
        ),
    )["frr.conf"]
    assert "router isis NET1" in custom
    assert "ip router isis NET1" in custom
    assert "net 49.0002.0100.0000.0001.00" in custom
    assert " isis hello-interval 3" in custom
    assert " isis hello-multiplier 4" in custom


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (frr.FrrOptions(isis_instance="1bad"), "invalid IS-IS instance"),
        (frr.FrrOptions(area="49"), "invalid IS-IS area"),
        (frr.FrrOptions(area="49.00"), "invalid IS-IS area"),
        (frr.FrrOptions(area="XY.0001"), "invalid IS-IS area"),
        (frr.FrrOptions(hello_interval=0), "hello_interval"),
        (frr.FrrOptions(hello_interval=601), "hello_interval"),
        (frr.FrrOptions(hello_multiplier=1), "hello_multiplier"),
    ],
)
def test_option_validation(topo, options, message):
    with pytest.raises(GenerationError, match=message):
        frr.render_node(topo, "pe1", options=options)


def test_unknown_node_is_rejected(topo):
    with pytest.raises(TopologyError):
        frr.render_node(topo, "ghost")


def test_every_node_gets_unique_identifiers(topo):
    files = frr.render_underlay(topo)
    assert sorted(files) == sorted(topo.nodes)
    nets = [lines_matching(f["frr.conf"], r"^ net (\S+)$")[0] for f in files.values()]
    prefixes = [
        lines_matching(f["frr.conf"], r"^ segment-routing prefix (\S+) index \d+$")[0]
        for f in files.values()
    ]
    assert len(set(nets)) == len(set(prefixes)) == 8


def test_write_underlay_creates_one_directory_per_node(topo, tmp_path: Path):
    files = frr.render_underlay(topo)
    written = frr.write_underlay(files, tmp_path / "out")
    assert len(written) == 24
    for node in topo.nodes:
        assert (tmp_path / "out" / node / "frr.conf").read_text(encoding="utf-8") == files[node][
            "frr.conf"
        ]


# ---------------------------------------------------------------- containerlab
def test_containerlab_topology(topo):
    document = yaml.safe_load(frr.render_containerlab(topo))
    assert document["name"] == "srpce-lab"
    assert document["topology"]["kinds"]["linux"]["image"] == frr.DEFAULT_FRR_IMAGE
    nodes = document["topology"]["nodes"]
    assert sorted(nodes) == sorted(topo.nodes)
    pe1 = nodes["pe1"]
    assert pe1["kind"] == "linux"
    assert pe1["binds"] == [
        "configs/pe1/daemons:/etc/frr/daemons",
        "configs/pe1/frr.conf:/etc/frr/frr.conf",
        "configs/pe1/vtysh.conf:/etc/frr/vtysh.conf",
    ]
    assert "sysctl -w net.mpls.platform_labels=100000" in pe1["exec"]
    assert {f"sysctl -w net.mpls.conf.eth{i}.input=1" for i in (1, 2, 3)} <= set(pe1["exec"])
    expected = {
        frozenset({f"{link.a}:{link.forward.src_if}", f"{link.b}:{link.reverse.src_if}"})
        for link in topo.links.values()
    }
    assert {frozenset(link["endpoints"]) for link in document["topology"]["links"]} == expected
    assert len(document["topology"]["links"]) == 12


def test_containerlab_options(topo):
    text = frr.render_containerlab(
        topo,
        lab_name="demo",
        image="example.org/frr:9",
        configs_dir="cfg/x",
        file_name="d.clab.yml",
    )
    document = yaml.safe_load(text)
    assert document["name"] == "demo"
    assert "example.org/frr:9" in text
    assert document["topology"]["nodes"]["p1"]["binds"][0] == "cfg/x/p1/daemons:/etc/frr/daemons"
    assert "containerlab deploy -t d.clab.yml" in text


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"lab_name": "1bad"}, "invalid lab name"),
        ({"lab_name": "has space"}, "invalid lab name"),
        ({"image": ""}, "invalid container image"),
        ({"image": "a b"}, "invalid container image"),
    ],
)
def test_containerlab_validation(topo, kwargs, message):
    with pytest.raises(GenerationError, match=message):
        frr.render_containerlab(topo, **kwargs)


def test_lab_rejects_interface_names_that_break_sysctl_paths():
    topo = make_topology([("x", "y", 1, {"a": {"node": "x", "interface": "eth1.100"}})])
    with pytest.raises(GenerationError, match="cannot be used in the lab"):
        frr.render_containerlab(topo)


def test_verify_script_content(topo, policies):
    script = frr.render_verify_script(topo, policies)
    assert script.startswith("#!/usr/bin/env bash")
    assert 'LAB="${LAB:-srpce-lab}"' in script
    assert "-eq 5 ]; report" in script  # p2 has five adjacencies
    assert 'grep -Eq "^ *16014 "' in script
    assert "p2: label 16014 (p4)" in script
    assert "p2: label 16012" not in script  # a router does not look for its own node SID
    assert 'vty pe1 "show sr-te policy"' in script
    assert "policy PE1-PE2-LOWLAT" in script
    quiet = frr.render_verify_script(topo, lab_name="x1", clab_file="x1.clab.yml")
    assert "(no SR-TE policies were embedded in this lab)" in quiet
    assert "x1.clab.yml" in quiet
    with pytest.raises(GenerationError, match="invalid lab name"):
        frr.render_verify_script(topo, lab_name="bad name")


# ------------------------------------------------------------------------- IOS-XR
def test_iosxr_matches_the_golden_file(topo, policies):
    text = iosxr.render_policies(topo, policies, "pe1")
    assert text == (GOLDEN / "pe1.iosxr.cfg").read_text(encoding="utf-8")


def test_iosxr_structure(topo, policies):
    text = iosxr.render_policies(topo, policies, "pe3")
    assert text.index("segment-routing") < text.index(
        "  segment-list name PE3-PE4-AVOID-SRLG10-primary"
    )
    assert "   index 10 mpls label 16011" in text
    assert "   index 20 mpls label 16004" in text
    assert "  policy PE3-PE4-AVOID-SRLG10" in text
    assert "   color 300 end-point ipv4 10.0.0.4" in text
    assert "   binding-sid mpls 30002" in text
    assert "    preference 200\n     explicit segment-list PE3-PE4-AVOID-SRLG10-primary" in text
    assert "not validated against a live IOS-XR device" in text


def test_iosxr_for_a_router_without_policies(topo, policies):
    text = iosxr.render_policies(topo, policies, "pe4")
    assert "segment-routing" not in text
    assert text.startswith("! Generated by SRPCE")
    with pytest.raises(TopologyError):
        iosxr.render_policies(topo, policies, "ghost")


# -------------------------------------------------------- target dispatch and I/O
def test_render_policy_configs(topo, policies):
    assert POLICY_TARGETS == ("frr", "iosxr")
    frr_files = render_policy_configs(topo, policies, "frr")
    assert sorted(frr_files) == ["pe1.frr.conf", "pe2.frr.conf", "pe3.frr.conf"]
    xr_files = render_policy_configs(topo, policies, "iosxr")
    assert sorted(xr_files) == ["pe1.iosxr.cfg", "pe2.iosxr.cfg", "pe3.iosxr.cfg"]
    with pytest.raises(GenerationError, match="unknown target 'junos'"):
        render_policy_configs(topo, policies, "junos")


def test_write_files(tmp_path: Path):
    written = write_files({"b.cfg": "two\n", "a.cfg": "one\n"}, tmp_path / "nested" / "dir")
    assert [p.name for p in written] == ["a.cfg", "b.cfg"]
    assert (tmp_path / "nested" / "dir" / "a.cfg").read_text(encoding="utf-8") == "one\n"
