"""Tests for the REST API."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from helpers import EXAMPLES
from srpce import __version__
from srpce import api as api_module
from srpce.api import create_app
from srpce.errors import GenerationError, SrpceError


@pytest.fixture
def client() -> TestClient:
    return TestClient(
        create_app(EXAMPLES / "backbone.yaml", EXAMPLES / "demands.yaml", EXAMPLES / "intents.yaml")
    )


@pytest.fixture
def bare() -> TestClient:
    """An app started with only a topology (no default demands or intents)."""
    return TestClient(create_app(EXAMPLES / "backbone.yaml"))


# --------------------------------------------------------------------------- system
def test_health_and_topology(client):
    health = client.get("/healthz")
    assert health.status_code == 200
    assert health.json() == {
        "status": "ok",
        "version": __version__,
        "topology": "carrier-core-8",
        "nodes": 8,
        "links": 12,
    }
    topology = client.get("/v1/topology").json()
    assert topology["name"] == "carrier-core-8"
    assert len(topology["nodes"]) == 8


def test_openapi_documents_every_endpoint(client):
    schema = client.get("/openapi.json").json()
    assert set(schema["paths"]) == {
        "/healthz",
        "/v1/topology",
        "/v1/topology/reload",
        "/v1/paths",
        "/v1/paths/disjoint",
        "/v1/tilfa",
        "/v1/simulate",
        "/v1/place",
        "/v1/compile",
    }
    assert client.get("/docs").status_code == 200
    assert client.get("/nope").status_code == 404


# ------------------------------------------------------------------------------ paths
def test_compute_path(client):
    body = client.post("/v1/paths", json={"src": "pe1", "dst": "pe2"}).json()
    assert body["labels"] == [16014, 16002]
    assert body["encode_mode"] == "exact"
    assert body["path"]["nodes"] == ["pe1", "p1", "pe4", "p4", "pe2"]


def test_compute_path_with_constraints(client):
    request = {
        "src": "pe1",
        "dst": "pe2",
        "constraints": {"metric": "delay", "exclude_srlgs": [], "max_delay_us": 4500},
    }
    body = client.post("/v1/paths", json=request).json()
    assert body["labels"] == [16012, 16014, 16002]
    assert body["constraints"]["max_delay_us"] == 4500
    ecmp = client.post("/v1/paths", json={"src": "pe1", "dst": "pe2", "ecmp": True}).json()
    assert ecmp["labels"] == [16002]
    assert ecmp["forwarding_paths"] == 2
    via = client.post(
        "/v1/paths", json={"src": "pe1", "dst": "pe4", "constraints": {"via": ["p2"]}}
    ).json()
    assert via["labels"] == [16012, 16004]


@pytest.mark.parametrize(
    ("request_body", "status", "error"),
    [
        ({"src": "pe1", "dst": "ghost"}, 422, "ConstraintError"),
        ({"src": "pe1", "dst": "pe1"}, 422, "ConstraintError"),
        (
            {"src": "pe1", "dst": "pe2", "constraints": {"include_any": ["nope"]}},
            422,
            "ConstraintError",
        ),
        (
            {"src": "pe1", "dst": "pe2", "ecmp": True, "constraints": {"metric": "delay"}},
            422,
            "ConstraintError",
        ),
        (
            {"src": "pe1", "dst": "pe2", "constraints": {"exclude_nodes": ["p1", "p2"]}},
            404,
            "NoPathError",
        ),
    ],
)
def test_path_errors_map_to_http_statuses(client, request_body, status, error):
    response = client.post("/v1/paths", json=request_body)
    assert response.status_code == status
    assert response.json()["error"] == error
    assert response.json()["detail"]


@pytest.mark.parametrize(
    "request_body",
    [
        {"src": "pe1", "dst": "pe2", "bogus": 1},
        {"src": "pe1"},
        {"src": "pe1", "dst": "pe2", "constraints": {"metric": "hops"}},
        {"src": "pe1", "dst": "pe2", "constraints": {"max_hops": 0}},
        {"src": "pe1", "dst": "pe2", "constraints": {"bandwidth_mbps": -1}},
        {"src": "pe1", "dst": "pe2", "k": 0},
    ],
)
def test_schema_violations_are_rejected_with_422(client, request_body):
    assert client.post("/v1/paths", json=request_body).status_code == 422


def test_disjoint_pairs(client):
    for mode, total in (("link", 80), ("node", 80), ("srlg", 95)):
        body = client.post(
            "/v1/paths/disjoint", json={"src": "pe1", "dst": "pe2", "mode": mode}
        ).json()
        assert body["total_cost"] == total
        assert body["optimal"]
        assert body["mode"] == mode
    default = client.post("/v1/paths/disjoint", json={"src": "pe1", "dst": "pe2"}).json()
    assert default["mode"] == "link"


def test_disjoint_errors(client):
    none = client.post(
        "/v1/paths/disjoint",
        json={"src": "pe1", "dst": "pe2", "constraints": {"max_hops": 3}},
    )
    assert none.status_code == 404
    assert none.json()["error"] == "NoPathError"
    via = client.post(
        "/v1/paths/disjoint",
        json={"src": "pe1", "dst": "pe2", "constraints": {"via": ["p1"]}},
    )
    assert via.status_code == 422
    assert (
        client.post(
            "/v1/paths/disjoint", json={"src": "pe1", "dst": "pe2", "mode": "fibre"}
        ).status_code
        == 422
    )


# ----------------------------------------------------------------------------- TI-LFA
def test_tilfa(client):
    body = client.get("/v1/tilfa").json()
    assert body["mode"] == "link"
    assert body["total"] == 62
    assert body["coverage_pct"] == 100.0
    assert "protections" not in body
    srlg = client.get("/v1/tilfa", params={"protection": "srlg"}).json()
    assert srlg["repaired"] == 51
    focused = client.get("/v1/tilfa", params={"plr": "pe1", "dst": "pe3", "detail": "true"}).json()
    assert [p["repair_labels"] for p in focused["protections"]] == [[24002]]


def test_tilfa_errors(client):
    assert client.get("/v1/tilfa", params={"plr": "ghost"}).status_code == 422
    assert client.get("/v1/tilfa", params={"protection": "fibre"}).status_code == 422


# ---------------------------------------------------------------------------- simulate
def test_simulate_with_default_demands(client):
    body = client.post("/v1/simulate", json={}).json()
    assert body["violations"] == 15
    assert body["worst"] == "link:L04"
    assert len(body["scenarios"]) == 22
    assert "placement" not in body
    assert body["baseline"]["max_utilization"] == pytest.approx(0.6475)


def test_simulate_options(client):
    placed = client.post("/v1/simulate", json={"place": True}).json()
    assert placed["violations"] == 11
    assert placed["placement"]["steering"] == {"d01": "pe1-to-pe2-100"}
    subset = client.post("/v1/simulate", json={"scenarios": ["srlg"], "threshold": 1.0}).json()
    assert [s["name"] for s in subset["scenarios"]] == ["srlg:10", "srlg:20"]
    inline = client.post(
        "/v1/simulate",
        json={
            "demands": [{"name": "x", "src": "pe1", "dst": "pe2", "mbps": 50000}],
            "scenarios": ["link"],
        },
    ).json()
    # 50 Gbps splits 25 Gbps per plane; the 40G ring links of each plane carry 62.5 %.
    assert inline["baseline"]["max_utilization"] == pytest.approx(0.625)


@pytest.mark.parametrize(
    "request_body",
    [
        {"threshold": 0},
        {"scenarios": ["fibre"]},
        {"max_util": 2},
        {"demands": [{"name": "x", "src": "pe1", "dst": "ghost", "mbps": 5}]},
        {"demands": [{"name": "x", "src": "pe1", "dst": "pe2", "mbps": 0}]},
        {"demands": [{"name": "x", "src": "pe1", "dst": "pe1", "mbps": 5}]},
    ],
)
def test_simulate_validation(client, request_body):
    assert client.post("/v1/simulate", json=request_body).status_code == 422


def test_simulate_without_any_demands(bare):
    response = bare.post("/v1/simulate", json={})
    assert response.status_code == 422
    assert "no default traffic matrix" in response.json()["detail"]


# ------------------------------------------------------------------------------ place
def test_place(client):
    body = client.post("/v1/place", json={"max_util": 0.6}).json()
    assert body["improved"]
    assert body["steering"] == {"d01": "pe1-to-pe2-100"}
    assert body["files"] == {}
    rendered = client.post("/v1/place", json={"max_util": 0.6, "target": "frr"}).json()
    assert list(rendered["files"]) == ["pe1.frr.conf"]
    assert "policy color 100 endpoint 10.0.0.2" in rendered["files"]["pe1.frr.conf"]
    nothing = client.post("/v1/place", json={}).json()
    assert nothing["policies"] == []
    assert nothing["files"] == {}
    inline = client.post(
        "/v1/place",
        json={
            # 45 Gbps towards pe3 overloads the 40G link L04; moving one demand over the chord
            # and p3 (whose last hop L05 is idle in that direction) restores 90 % headroom.
            "demands": [
                {"name": "a", "src": "pe1", "dst": "pe3", "mbps": 15000},
                {"name": "b", "src": "pe1", "dst": "pe3", "mbps": 15000},
                {"name": "c", "src": "pe1", "dst": "pe3", "mbps": 15000},
            ],
            "max_util": 0.9,
            "metric": "delay",
            "target": "iosxr",
        },
    ).json()
    assert inline["improved"]
    assert len(inline["policies"]) == 1
    assert inline["unresolved"] == []
    assert list(inline["files"]) == ["pe1.iosxr.cfg"]
    assert inline["baseline"]["max_utilization"] > 1.0 > inline["optimized"]["max_utilization"]


def test_place_validation(client, bare):
    assert client.post("/v1/place", json={"max_util": 0}).status_code == 422
    assert client.post("/v1/place", json={"target": "junos"}).status_code == 422
    assert bare.post("/v1/place", json={}).status_code == 422


# ---------------------------------------------------------------------------- compile
def test_compile_default_intents(client):
    body = client.post("/v1/compile", json={}).json()
    assert body["policies"][0]["name"] == "PE1-PE2-LOWLAT"
    assert body["files"] == {}
    assert body["topology"] == "carrier-core-8"
    frr = client.post("/v1/compile", json={"target": "frr"}).json()
    assert sorted(frr["files"]) == ["pe1.frr.conf", "pe2.frr.conf", "pe3.frr.conf"]
    xr = client.post("/v1/compile", json={"target": "iosxr"}).json()
    assert "binding-sid mpls 30000" in xr["files"]["pe1.iosxr.cfg"]


def test_compile_inline_policies(bare):
    request = {
        "policies": [
            {
                "name": "A",
                "headend": "pe1",
                "endpoint": "pe3",
                "color": 7,
                "constraints": {"exclude_links": ["L02"]},
            }
        ],
        "target": "frr",
    }
    body = bare.post("/v1/compile", json=request).json()
    assert body["policies"][0]["candidate_paths"][0]["labels"] == [24002, 16003]
    assert "mpls label 24002" in body["files"]["pe1.frr.conf"]


def test_compile_errors(client, bare):
    assert bare.post("/v1/compile", json={}).status_code == 422
    broken = client.post("/v1/compile", json={"policies": [{"name": "A"}]})
    assert broken.status_code == 422
    assert "missing required key" in broken.json()["detail"]
    infeasible = client.post(
        "/v1/compile",
        json={
            "policies": [
                {
                    "name": "A",
                    "headend": "pe1",
                    "endpoint": "pe2",
                    "color": 1,
                    "constraints": {"max_hops": 1},
                }
            ]
        },
    )
    assert infeasible.status_code == 404
    assert client.post("/v1/compile", json={"target": "junos"}).status_code == 422


# ----------------------------------------------------------------------------- reload
def test_reload_picks_up_file_changes_and_survives_bad_files(tmp_path: Path):
    topology_file = tmp_path / "topology.yaml"
    original = (EXAMPLES / "backbone.yaml").read_text(encoding="utf-8")
    topology_file.write_text(original, encoding="utf-8")
    client = TestClient(create_app(topology_file))
    assert client.get("/healthz").json()["topology"] == "carrier-core-8"

    topology_file.write_text(
        original.replace("name: carrier-core-8", "name: renamed", 1), encoding="utf-8"
    )
    reloaded = client.post("/v1/topology/reload").json()
    assert reloaded == {"status": "reloaded", "topology": "renamed", "nodes": 8, "links": 12}
    assert client.get("/healthz").json()["topology"] == "renamed"

    topology_file.write_text("nodes: [unclosed", encoding="utf-8")
    failed = client.post("/v1/topology/reload")
    assert failed.status_code == 400
    assert failed.json()["error"] == "TopologyError"
    assert (
        client.get("/healthz").json()["topology"] == "renamed"
    )  # the last good state still serves
    assert client.post("/v1/paths", json={"src": "pe1", "dst": "pe2"}).status_code == 200


def test_startup_fails_fast_on_a_bad_topology(tmp_path: Path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("nodes: []\nlinks: []\n", encoding="utf-8")
    with pytest.raises(SrpceError):
        create_app(bad)


# ----------------------------------------------------------- error-class translation
def test_generic_and_generation_errors_have_their_own_statuses(client, monkeypatch):
    def explode(*_args, **_kwargs):
        raise SrpceError("boom")

    monkeypatch.setattr(api_module, "solve_path", explode)
    response = client.post("/v1/paths", json={"src": "pe1", "dst": "pe2"})
    assert response.status_code == 400
    assert response.json() == {
        "error": "SrpceError",
        "detail": "boom",
    }

    def render_failure(*_args, **_kwargs):
        raise GenerationError("template broke")

    monkeypatch.setattr(api_module, "render_policy_configs", render_failure)
    response = client.post("/v1/compile", json={"target": "frr"})
    assert response.status_code == 500
    assert response.json()["error"] == "GenerationError"
