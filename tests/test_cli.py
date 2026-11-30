"""Tests for the command-line interface."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from helpers import EXAMPLES, make_document
from srpce import __version__
from srpce.cli import EXIT_ERROR, EXIT_GATE, EXIT_OK, main

TOPO = str(EXAMPLES / "backbone.yaml")
DEMANDS = str(EXAMPLES / "demands.yaml")
INTENTS = str(EXAMPLES / "intents.yaml")
T = ["-t", TOPO]


def run(capsys, *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def run_json(capsys, *argv: str):
    code, out, err = run(capsys, *argv)
    assert code == EXIT_OK, err
    return json.loads(out)


# ------------------------------------------------------------------ meta behaviour
def test_version_and_usage(capsys):
    with pytest.raises(SystemExit) as caught:
        main(["--version"])
    assert caught.value.code == 0
    assert capsys.readouterr().out.strip() == f"srpce {__version__}"
    with pytest.raises(SystemExit) as caught:
        main([])
    assert caught.value.code == 2
    with pytest.raises(SystemExit) as caught:
        main(["path", "-t", TOPO])  # missing SRC DST
    assert caught.value.code == 2


def test_module_entry_point():
    result = subprocess.run(
        [sys.executable, "-m", "srpce", "--version"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0
    assert result.stdout.strip() == f"srpce {__version__}"


# ------------------------------------------------------------------- validate / show
def test_validate_ok(capsys):
    code, out, _ = run(capsys, "validate", *T)
    assert code == EXIT_OK
    assert (
        out.strip() == "OK: carrier-core-8 is valid: 8 nodes, 12 links, 2 SRLG(s), SRGB 16000-23999"
    )


def test_validate_warns_about_single_homed_nodes(capsys, tmp_path: Path):
    file = tmp_path / "leaf.yaml"
    file.write_text(
        yaml.safe_dump(
            make_document([("a", "b", 1), ("b", "c", 1), ("c", "a", 1), ("c", "leaf", 1)])
        ),
        encoding="utf-8",
    )
    code, out, _ = run(capsys, "validate", "-t", str(file))
    assert code == EXIT_OK
    assert "warning: leaf has a single link" in out
    assert "warning: a" not in out


def test_validate_reports_every_problem(capsys, tmp_path: Path):
    document = make_document([("a", "b", 1)])
    document["links"][0]["igp_metric"] = 0
    document["nodes"][0]["router_id"] = "bad"
    file = tmp_path / "bad.yaml"
    file.write_text(yaml.safe_dump(document), encoding="utf-8")
    code, out, err = run(capsys, "validate", "-t", str(file))
    assert code == EXIT_ERROR
    assert out == ""
    assert err.startswith("error: 2 problem(s) found in")


def test_missing_topology_file(capsys):
    code, _, err = run(capsys, "validate", "-t", "/nonexistent/topology.yaml")
    assert code == EXIT_ERROR
    assert "cannot read topology file" in err


def test_show_formats(capsys):
    _, text, _ = run(capsys, "show", *T)
    assert text.startswith("Topology carrier-core-8")
    data = run_json(capsys, "show", *T, "--format", "json")
    assert data["name"] == "carrier-core-8"
    assert len(data["links"]) == 12
    _, mermaid, _ = run(capsys, "show", *T, "--format", "mermaid")
    assert mermaid.startswith("graph LR")
    _, dot, _ = run(capsys, "show", *T, "--format", "dot")
    assert dot.startswith('graph "carrier-core-8"')


# ----------------------------------------------------------------------------- path
@pytest.mark.parametrize(
    ("args", "labels"),
    [
        (["pe1", "pe2"], [16014, 16002]),
        (["pe1", "pe2", "--ecmp"], [16002]),
        (["pe1", "pe2", "--metric", "delay"], [16012, 16014, 16002]),
        (["pe1", "pe2", "--metric", "te"], [16014, 16002]),
        (["pe1", "pe2", "--include-any", "plane-a"], [16013, 16002]),
        (["pe1", "pe2", "--include-all", "plane-a"], [16013, 16002]),
        (["pe1", "pe2", "--exclude-any", "plane-b"], [16013, 16002]),
        (["pe1", "pe2", "--exclude-node", "p1"], [16013, 16002]),
        (["pe1", "pe2", "--exclude-link", "L02,L12"], [16014, 16002]),
        (["pe3", "pe4", "--exclude-srlg", "10"], [16011, 16004]),
        (["pe1", "pe4", "--via", "p2"], [16012, 16004]),
        (["pe1", "pe2", "--max-hops", "3"], [16012, 16014, 16002]),
        (["pe1", "pe2", "--bandwidth", "50000"], [16012, 16014, 16002]),
        (["pe1", "pe2", "--max-delay-us", "4500"], [16012, 16014, 16002]),
        (["pe1", "pe2", "--max-cost", "40", "--k", "5"], [16014, 16002]),
        (["pe1", "pe3", "--exclude-link", "L02"], [24002, 16003]),
    ],
)
def test_path_constraint_flags(capsys, args, labels):
    data = run_json(capsys, "path", *T, *args, "--format", "json")
    assert data["labels"] == labels
    assert data["forwarding_paths"] >= 1


def test_path_text_output(capsys):
    code, out, _ = run(capsys, "path", *T, "pe1", "pe2", "--ecmp")
    assert code == EXIT_OK
    assert out.splitlines()[0] == "constraints: metric=igp"
    assert "segment list (ecmp-safe, 1 label(s)): [16002]" in out
    assert "the segment list expands to 2 equal-cost forwarding paths" in out


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["pe1", "ghost"], "unknown node 'ghost'"),
        (["pe1", "pe1"], "must be different"),
        (["pe1", "pe2", "--include-any", "nope"], "unknown affinity"),
        (["pe1", "pe2", "--exclude-node", "p1,p2"], "no path pe1 -> pe2 satisfies"),
        (["pe1", "pe2", "--ecmp", "--metric", "delay"], "ECMP-safe encoding requires"),
        (["pe1", "pe2", "--ecmp", "--max-hops", "9"], "ECMP-safe encoding requires"),
        (["pe1", "pe2", "--max-hops", "1"], "no path pe1 -> pe2 satisfies"),
    ],
)
def test_path_errors(capsys, args, message):
    code, out, err = run(capsys, "path", *T, *args)
    assert code == EXIT_ERROR
    assert out == ""
    assert message in err
    assert err.startswith("error: ")


def test_bad_srlg_list_is_a_usage_error():
    with pytest.raises(SystemExit) as caught:
        main(["path", *T, "pe1", "pe2", "--exclude-srlg", "ten"])
    assert caught.value.code == 2


# ------------------------------------------------------------------------- disjoint
@pytest.mark.parametrize(("mode", "total"), [("link", 80), ("node", 80), ("srlg", 95)])
def test_disjoint_modes(capsys, mode, total):
    data = run_json(capsys, "disjoint", *T, "pe1", "pe2", "--mode", mode, "--format", "json")
    assert data["total_cost"] == total
    assert data["optimal"]
    assert data["mode"] == mode
    assert data["primary"]["path"]["cost"] <= data["secondary"]["path"]["cost"]
    assert data["primary"]["labels"]
    assert data["secondary"]["labels"]


def test_disjoint_text_and_constraints(capsys):
    code, out, _ = run(
        capsys,
        "disjoint",
        *T,
        "pe1",
        "pe2",
        "--mode",
        "srlg",
        "--metric",
        "delay",
        "--max-delay-us",
        "7000",
    )
    assert code == EXIT_OK
    assert out.splitlines()[0] == "srlg-disjoint pair, total delay cost 10000 (optimal)"
    assert "pe1 -> p2 -> p4 -> pe2" in out


def test_disjoint_errors(capsys):
    code, _, err = run(capsys, "disjoint", *T, "pe1", "pe2", "--max-hops", "3")
    assert code == EXIT_ERROR
    assert "disjoint path pair" in err
    with pytest.raises(SystemExit) as caught:
        main(["disjoint", *T, "pe1", "pe2", "--mode", "fibre"])
    assert caught.value.code == 2


# ---------------------------------------------------------------------------- tilfa
def test_tilfa_summary(capsys):
    code, out, _ = run(capsys, "tilfa", *T)
    assert code == EXIT_OK
    assert out.startswith("TI-LFA link-protection analysis: carrier-core-8")
    assert "coverage                                   : 100.0%" in out
    assert "(PLR, protected link, destination) triples : 62" in out


@pytest.mark.parametrize(("mode", "repaired"), [("link", 50), ("node", 50), ("srlg", 51)])
def test_tilfa_json_modes(capsys, mode, repaired):
    data = run_json(capsys, "tilfa", *T, "--protection", mode, "--format", "json")
    assert data["repaired"] == repaired
    assert data["coverage_pct"] == 100.0
    assert "protections" not in data


def test_tilfa_detail_and_explain(capsys):
    _, detail, _ = run(capsys, "tilfa", *T, "--detail")
    assert "protected edge" in detail
    assert "pe1:eth2" in detail
    _, explained, _ = run(capsys, "tilfa", *T, "--plr", "pe1", "--dst", "pe3")
    assert "PLR pe1, protected link L02" in explained
    assert "repair list (adjacency, 1 label(s)): [24002]" in explained
    _, srlg, _ = run(capsys, "tilfa", *T, "--plr", "pe1", "--dst", "pe3", "--protection", "srlg")
    assert "srlg protection" in srlg
    assert "[16011]" in srlg
    _, nothing, _ = run(capsys, "tilfa", *T, "--plr", "pe1", "--dst", "pe1")
    assert nothing.startswith("nothing to protect")
    data = run_json(capsys, "tilfa", *T, "--plr", "pe1", "--dst", "pe3", "--format", "json")
    assert len(data["protections"]) == 1


def test_tilfa_gate(capsys, tmp_path: Path):
    code, _, err = run(capsys, "tilfa", *T, "--fail-on-gaps")
    assert code == EXIT_OK
    assert err == ""
    chain = tmp_path / "chain.yaml"
    chain.write_text(
        yaml.safe_dump(make_document([("a", "b", 1), ("b", "c", 1)])), encoding="utf-8"
    )
    code, out, err = run(capsys, "tilfa", "-t", str(chain), "--fail-on-gaps")
    assert code == EXIT_GATE
    assert "gate failed" in err
    assert "coverage" in out
    code, _, _ = run(capsys, "tilfa", "-t", str(chain))
    assert code == EXIT_OK  # without the gate flag the analysis only reports


def test_tilfa_errors(capsys):
    code, _, err = run(capsys, "tilfa", *T, "--plr", "ghost")
    assert code == EXIT_ERROR
    assert "unknown PLR node 'ghost'" in err


# ------------------------------------------------------------------------- simulate
def test_simulate_text(capsys):
    code, out, _ = run(capsys, "simulate", *T, "-d", DEMANDS, "--top", "4")
    assert code == EXIT_OK
    lines = out.splitlines()
    assert lines[0] == "Failure what-if analysis: carrier-core-8 (threshold 80.0%)"
    assert "link:L04" in out
    assert "126.0%" in out
    assert "... 18 more scenario(s) not shown" in out
    assert lines[-1].startswith("15 of 22 scenarios violate")


def test_simulate_options(capsys):
    data = run_json(
        capsys,
        "simulate",
        *T,
        "-d",
        DEMANDS,
        "--scenarios",
        "srlg,link",
        "--threshold",
        "1.0",
        "--format",
        "json",
    )
    assert data["violations"] == 2
    assert len(data["scenarios"]) == 14
    assert {s["name"] for s in data["scenarios"] if s["violated"]} == {"link:L04", "link:L07"}
    assert [s["kind"] for s in data["scenarios"]].count("srlg") == 2
    assert not any(s["kind"] == "node" for s in data["scenarios"])
    placed = run_json(capsys, "simulate", *T, "-d", DEMANDS, "--place", "--format", "json")
    assert placed["violations"] == 11
    assert placed["placement"]["steering"] == {"d01": "pe1-to-pe2-100"}
    code, out, _ = run(capsys, "simulate", *T, "-d", DEMANDS, "--place", "--top", "1")
    assert code == EXIT_OK
    assert out.startswith("SR policies from placement in effect: 1 (target 60% per link)")


def test_simulate_gate(capsys):
    code, _, err = run(capsys, "simulate", *T, "-d", DEMANDS, "--fail-on-violation")
    assert code == EXIT_GATE
    assert "15 scenario(s) violate the 80% threshold" in err
    code, _, err = run(
        capsys, "simulate", *T, "-d", DEMANDS, "--fail-on-violation", "--threshold", "2.0"
    )
    assert code == EXIT_OK
    assert err == ""


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--scenarios", "fibre"], "unknown scenario kind"),
        (["--threshold", "0"], "threshold"),
        (["-d", "/nonexistent.yaml"], "cannot read demands file"),
    ],
)
def test_simulate_errors(capsys, args, message):
    argv = ["simulate", *T, "-d", DEMANDS, *args]
    code, _, err = run(capsys, *argv)
    assert code == EXIT_ERROR
    assert message in err


# --------------------------------------------------------------------------- place
def test_place_text_and_json(capsys):
    code, out, _ = run(capsys, "place", *T, "-d", DEMANDS, "--max-util", "0.6")
    assert code == EXIT_OK
    assert "after : max utilisation 55.1%" in out
    assert "steering: d01 -> pe1-to-pe2-100" in out
    data = run_json(capsys, "place", *T, "-d", DEMANDS, "--max-util", "0.6", "--format", "json")
    assert data["improved"]
    assert data["policies"][0]["binding_sid"] == 30000
    _, quiet, _ = run(capsys, "place", *T, "-d", DEMANDS)
    assert "steered demands / SR policies: 0" in quiet


def test_place_renders_configuration(capsys, tmp_path: Path):
    code, out, _ = run(capsys, "place", *T, "-d", DEMANDS, "--max-util", "0.6", "--target", "frr")
    assert code == EXIT_OK
    assert "# ===== pe1.frr.conf =====" in out
    assert "policy color 100 endpoint 10.0.0.2" in out
    target = tmp_path / "placed"
    code, out, _ = run(
        capsys,
        "place",
        *T,
        "-d",
        DEMANDS,
        "--max-util",
        "0.6",
        "--target",
        "iosxr",
        "--out",
        str(target),
    )
    assert code == EXIT_OK
    assert "wrote 1 file(s)" in out
    assert "color 100 end-point ipv4 10.0.0.2" in (target / "pe1.iosxr.cfg").read_text(
        encoding="utf-8"
    )
    code, out, _ = run(
        capsys,
        "place",
        *T,
        "-d",
        DEMANDS,
        "--max-util",
        "0.6",
        "--target",
        "frr",
        "--format",
        "json",
    )
    assert code == EXIT_OK
    assert "# =====" not in out


def test_place_errors(capsys):
    code, _, err = run(capsys, "place", *T, "-d", DEMANDS, "--max-util", "1.5")
    assert code == EXIT_ERROR
    assert "max_util" in err


# -------------------------------------------------------------------------- compile
def test_compile_text_and_json(capsys):
    code, out, _ = run(capsys, "compile", *T, "-i", INTENTS)
    assert code == EXIT_OK
    assert "policy PE1-PE2-LOWLAT" in out
    assert "labels [24002, 16003]" in out
    data = run_json(capsys, "compile", *T, "-i", INTENTS, "--target", "json")
    assert [p["name"] for p in data["policies"]][:2] == ["PE1-PE2-LOWLAT", "PE2-PE1-PLANE-B"]
    assert data["topology"] == "carrier-core-8"


def test_compile_vendor_targets(capsys, tmp_path: Path):
    code, out, _ = run(capsys, "compile", *T, "-i", INTENTS, "--target", "iosxr")
    assert code == EXIT_OK
    assert "# ===== pe2.iosxr.cfg =====" in out
    target = tmp_path / "frr"
    code, out, _ = run(
        capsys, "compile", *T, "-i", INTENTS, "--target", "frr", "--out", str(target)
    )
    assert code == EXIT_OK
    assert out.strip() == f"wrote 3 file(s) to {target}"
    assert sorted(p.name for p in target.iterdir()) == [
        "pe1.frr.conf",
        "pe2.frr.conf",
        "pe3.frr.conf",
    ]


def test_compile_errors(capsys, tmp_path: Path):
    code, _, err = run(capsys, "compile", *T, "-i", "/nonexistent.yaml")
    assert code == EXIT_ERROR
    assert "cannot read intents file" in err
    infeasible = tmp_path / "bad.yaml"
    infeasible.write_text(
        "policies:\n"
        "  - {name: X, headend: pe1, endpoint: pe2, color: 1, constraints: {max_hops: 1}}\n",
        encoding="utf-8",
    )
    code, _, err = run(capsys, "compile", *T, "-i", str(infeasible))
    assert code == EXIT_ERROR
    assert "no path pe1 -> pe2" in err


# -------------------------------------------------------------------------- underlay
def test_underlay_writes_the_lab(capsys, tmp_path: Path):
    out_dir = tmp_path / "configs"
    clab = tmp_path / "lab" / "x.clab.yml"
    script = tmp_path / "lab" / "scripts" / "verify.sh"
    code, out, _ = run(
        capsys,
        "underlay",
        *T,
        "-i",
        INTENTS,
        "-o",
        str(out_dir),
        "--clab",
        str(clab),
        "--verify-script",
        str(script),
        "--lab-name",
        "demo",
        "--image",
        "example.org/frr:1",
    )
    assert code == EXIT_OK
    assert "wrote 24 file(s) for 8 node(s)" in out
    assert "embedded 6 SR policies" in out
    assert "wrote containerlab topology" in out
    assert "wrote verification script" in out
    document = yaml.safe_load(clab.read_text(encoding="utf-8"))
    assert document["name"] == "demo"
    assert document["topology"]["kinds"]["linux"]["image"] == "example.org/frr:1"
    assert (
        document["topology"]["nodes"]["pe1"]["binds"][0]
        == "../configs/pe1/daemons:/etc/frr/daemons"
    )
    assert script.read_text(encoding="utf-8").count('LAB="${LAB:-demo}"') == 1
    assert script.stat().st_mode & 0o111
    assert (out_dir / "pe1" / "frr.conf").is_file()


def test_underlay_options(capsys, tmp_path: Path):
    out_dir = tmp_path / "plain"
    code, out, _ = run(
        capsys,
        "underlay",
        *T,
        "-o",
        str(out_dir),
        "--no-ti-lfa",
        "--isis-instance",
        "NET1",
        "--area",
        "49.0007",
    )
    assert code == EXIT_OK
    assert "embedded" not in out
    conf = (out_dir / "pe1" / "frr.conf").read_text(encoding="utf-8")
    assert "fast-reroute" not in conf
    assert "router isis NET1" in conf
    assert "49.0007.0100.0000.0001.00" in conf
    assert "traffic-eng" not in conf
    node_out = tmp_path / "node"
    run(capsys, "underlay", *T, "-o", str(node_out), "--node-protection")
    assert "isis fast-reroute ti-lfa node-protection" in (node_out / "p1" / "frr.conf").read_text(
        encoding="utf-8"
    )
    code, _, err = run(capsys, "underlay", *T, "-o", str(tmp_path / "x"), "--area", "49")
    assert code == EXIT_ERROR
    assert "invalid IS-IS area" in err


def test_underlay_verify_script_without_clab_uses_the_default_name(capsys, tmp_path: Path):
    script = tmp_path / "verify.sh"
    code, _, _ = run(
        capsys, "underlay", *T, "-o", str(tmp_path / "c"), "--verify-script", str(script)
    )
    assert code == EXIT_OK
    assert "srpce-lab.clab.yml" in script.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------- serve
def test_serve_starts_uvicorn(capsys, monkeypatch):
    import uvicorn

    captured: dict[str, object] = {}

    def fake_run(app, **kwargs):
        captured["app"] = app
        captured.update(kwargs)

    monkeypatch.setattr(uvicorn, "run", fake_run)
    code, _, _ = run(
        capsys, "serve", *T, "-d", DEMANDS, "-i", INTENTS, "--host", "0.0.0.0", "--port", "9999"
    )
    assert code == EXIT_OK
    assert captured["host"] == "0.0.0.0"
    assert captured["port"] == 9999
    assert captured["app"].title == "SRPCE API"  # type: ignore[attr-defined]


def test_serve_without_the_api_extra(capsys, monkeypatch):
    monkeypatch.setitem(sys.modules, "uvicorn", None)
    code, _, err = run(capsys, "serve", *T)
    assert code == EXIT_ERROR
    assert "pip install 'srpce[api]'" in err
