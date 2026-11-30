"""Tests for the committed lab: it must match the generator and parse in real FRR."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from helpers import EXAMPLES, LAB
from srpce.cli import main
from srpce.generators import frr
from srpce.policy import compute_policies

NODES = ["p1", "p2", "p3", "p4", "pe1", "pe2", "pe3", "pe4"]


def generated_lab(tmp_path: Path) -> Path:
    """Run the exact command used by ``make lab-configs`` into a scratch directory."""
    out = tmp_path / "lab"
    code = main(
        [
            "underlay",
            "-t",
            str(EXAMPLES / "backbone.yaml"),
            "-i",
            str(EXAMPLES / "intents.yaml"),
            "-o",
            str(out / "configs"),
            "--clab",
            str(out / "srpce-lab.clab.yml"),
            "--verify-script",
            str(out / "scripts" / "verify.sh"),
        ]
    )
    assert code == 0
    return out


def files_below(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_committed_lab_is_exactly_what_the_generator_produces(tmp_path: Path, capsys):
    regenerated = files_below(generated_lab(tmp_path))
    capsys.readouterr()
    committed = files_below(LAB)
    assert sorted(committed) == sorted(regenerated)
    stale = [name for name in committed if committed[name] != regenerated[name]]
    assert not stale, f"lab files out of date, run `make lab-configs`: {stale}"
    assert len(committed) == 8 * 3 + 2


def test_containerlab_file_matches_the_topology(topo):
    document = yaml.safe_load((LAB / "srpce-lab.clab.yml").read_text(encoding="utf-8"))
    nodes = document["topology"]["nodes"]
    assert sorted(nodes) == NODES
    for name, spec in nodes.items():
        for bind in spec["binds"]:
            host_path = bind.split(":", 1)[0]
            assert (LAB / host_path).is_file(), f"{name}: missing {host_path}"
        interfaces = {edge.src_if for edge in topo.out_edges(name)}
        wanted = {f"sysctl -w net.mpls.conf.{i}.input=1" for i in interfaces}
        assert wanted <= set(spec["exec"])
    endpoints = {frozenset(link["endpoints"]) for link in document["topology"]["links"]}
    assert len(endpoints) == len(topo.links) == 12
    assert frozenset({"pe1:eth3", "p2:eth5"}) in endpoints  # the parallel circuit L12
    assert re.fullmatch(
        r"quay\.io/frrouting/frr:\d+\.\d+\.\d+", document["topology"]["kinds"]["linux"]["image"]
    )


def test_lab_configs_agree_with_the_topology(topo):
    for name in NODES:
        conf = (LAB / "configs" / name / "frr.conf").read_text(encoding="utf-8")
        node = topo.node(name)
        assert f"hostname {name}" in conf
        assert f" segment-routing prefix {node.router_id}/32 index {node.sid_index}" in conf
        for edge in topo.out_edges(name):
            assert f"interface {edge.src_if}\n" in conf
            assert f" ip address {edge.src_ip}\n" in conf
            assert f"mpls lsp {edge.adj_sid} {edge.dst_ip.split('/')[0]} implicit-null" in conf


def test_embedded_policies_match_the_compiled_intents(topo, intents):
    for policy in compute_policies(topo, intents):
        conf = (LAB / "configs" / policy.headend / "frr.conf").read_text(encoding="utf-8")
        assert (
            f"  policy color {policy.color} endpoint {topo.node(policy.endpoint).router_id}" in conf
        )
        assert f"   binding-sid {policy.binding_sid}" in conf
        for candidate in policy.candidates:
            for index, label in enumerate(candidate.labels, start=1):
                assert f"   index {index * 10} mpls label {label}" in conf


def test_verify_script_is_valid_bash():
    script = LAB / "scripts" / "verify.sh"
    bash = shutil.which("bash")
    assert bash is not None
    result = subprocess.run([bash, "-n", str(script)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_generator_marks_the_verify_script_executable(tmp_path: Path, capsys):
    # The committed file's mode bit is not guaranteed to survive archives or Windows checkouts,
    # so the contract tested here is the generator's output (and nothing depends on the bit).
    script = generated_lab(tmp_path) / "scripts" / "verify.sh"
    capsys.readouterr()
    assert os.access(script, os.X_OK)


# ------------------------------------------------------------- FRR's own parser
def run_vtysh(path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["vtysh", "-C", "-f", str(path)], capture_output=True, text=True, timeout=120, check=False
    )


@pytest.fixture(scope="module")
def vtysh_check(tmp_path_factory) -> Callable[[Path], subprocess.CompletedProcess[str]]:
    """FRR's dry-run validator, after proving it accepts good and rejects bad configuration."""
    if shutil.which("vtysh") is None:
        pytest.skip("FRR (vtysh) is not installed")
    work = tmp_path_factory.mktemp("vtysh")
    good = work / "good.conf"
    good.write_text("hostname probe\nend\n", encoding="utf-8")
    bad = work / "bad.conf"
    bad.write_text("hostname probe\nthis-is-not-a-command\nend\n", encoding="utf-8")
    if run_vtysh(good).returncode != 0:
        pytest.skip("vtysh cannot run a dry-run in this environment")
    if run_vtysh(bad).returncode == 0:
        pytest.skip("this vtysh does not report configuration errors in dry-run mode")
    return run_vtysh


@pytest.mark.parametrize("node", NODES)
def test_committed_frr_configs_parse_in_frr(vtysh_check, node):
    result = vtysh_check(LAB / "configs" / node / "frr.conf")
    assert result.returncode == 0, result.stdout + result.stderr


def test_fresh_underlay_with_every_option_parses_in_frr(vtysh_check, topo, intents, tmp_path: Path):
    policies = compute_policies(topo, intents)
    options = frr.FrrOptions(
        node_protection=True, isis_instance="NET1", area="49.0099", hello_interval=2
    )
    written = frr.write_underlay(frr.render_underlay(topo, policies, options), tmp_path)
    for path in written:
        if path.name == "frr.conf":
            result = vtysh_check(path)
            assert result.returncode == 0, f"{path}: {result.stdout}{result.stderr}"


def test_frr_rejects_a_corrupted_config(vtysh_check, tmp_path: Path):
    broken = (LAB / "configs" / "pe1" / "frr.conf").read_text(encoding="utf-8")
    corrupted = tmp_path / "frr.conf"
    corrupted.write_text(
        broken.replace("segment-routing on", "segment-routing maybe"), encoding="utf-8"
    )
    assert vtysh_check(corrupted).returncode != 0
