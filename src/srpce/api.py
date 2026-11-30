"""REST API: the PCE northbound interface.

Run with ``srpce serve -t topology.yaml`` (needs the ``api`` extra) or embed
:func:`create_app` in an ASGI server. Interactive documentation is served at ``/docs``.

The API is intentionally unauthenticated and stateless: bind it to localhost or put it
behind a reverse proxy that provides TLS and access control.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import __version__
from .cspf import Constraints
from .errors import (
    ConstraintError,
    GenerationError,
    NoPathError,
    SrpceError,
    TopologyError,
)
from .generators import render_policy_configs
from .model import Topology
from .placement import place_demands
from .policy import PolicyIntent, SrPolicy, compute_policies, intents_from_data, load_intents
from .render import coverage_dict, placement_dict, policy_dict, topology_dict, whatif_dict
from .services import solve_disjoint, solve_path
from .spf import FibCache
from .tilfa import analyze_tilfa
from .topology import load_topology
from .traffic import Demand, analyze_failures, demands_from_data, load_demands

ScenarioKind = Literal["link", "node", "srlg"]


def _all_scenarios() -> list[ScenarioKind]:
    return ["link", "node", "srlg"]


@dataclass(frozen=True)
class Context:
    """Immutable snapshot served by the app; swapped atomically on reload."""

    topology: Topology
    fib: FibCache
    demands: tuple[Demand, ...]
    intents: tuple[PolicyIntent, ...]


class ConstraintsModel(BaseModel):
    """Path constraints (see :class:`srpce.cspf.Constraints`)."""

    model_config = ConfigDict(extra="forbid")

    metric: Literal["igp", "te", "delay"] = "igp"
    bandwidth_mbps: float = Field(default=0.0, ge=0)
    include_any: list[str] = Field(default_factory=list)
    include_all: list[str] = Field(default_factory=list)
    exclude_any: list[str] = Field(default_factory=list)
    exclude_nodes: list[str] = Field(default_factory=list)
    exclude_links: list[str] = Field(default_factory=list)
    exclude_srlgs: list[int] = Field(default_factory=list)
    via: list[str] = Field(default_factory=list)
    max_hops: int | None = Field(default=None, ge=1)
    max_delay_us: int | None = Field(default=None, ge=1)
    max_cost: int | None = Field(default=None, ge=1)

    def to_constraints(self) -> Constraints:
        return Constraints.from_mapping(self.model_dump(exclude_none=True))


class PathRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    src: str
    dst: str
    constraints: ConstraintsModel = Field(default_factory=ConstraintsModel)
    ecmp: bool = False
    k: int = Field(default=64, ge=1, le=10_000)


class DisjointRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    src: str
    dst: str
    mode: Literal["link", "node", "srlg"] = "link"
    constraints: ConstraintsModel = Field(default_factory=ConstraintsModel)
    ecmp: bool = False


class DemandModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    src: str
    dst: str
    mbps: float = Field(gt=0)


class SimulateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    demands: list[DemandModel] | None = None
    scenarios: list[ScenarioKind] = Field(default_factory=_all_scenarios)
    threshold: float = Field(default=0.8, gt=0, le=10)
    place: bool = False
    max_util: float = Field(default=0.6, gt=0, le=1)


class PlaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    demands: list[DemandModel] | None = None
    max_util: float = Field(default=0.8, gt=0, le=1)
    metric: Literal["igp", "te", "delay"] = "igp"
    target: Literal["frr", "iosxr"] | None = None


class CompileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policies: list[dict[str, Any]] | None = None
    target: Literal["json", "frr", "iosxr"] = "json"


def _load_context(
    topology_path: str | Path, demands_path: str | Path | None, intents_path: str | Path | None
) -> Context:
    topo = load_topology(topology_path)
    demands = tuple(load_demands(demands_path, topo)) if demands_path else ()
    intents = tuple(load_intents(intents_path)) if intents_path else ()
    return Context(topology=topo, fib=FibCache(topo), demands=demands, intents=intents)


def _resolve_demands(ctx: Context, supplied: list[DemandModel] | None) -> list[Demand]:
    if supplied is not None:
        return demands_from_data([d.model_dump() for d in supplied], ctx.topology, "request")
    if not ctx.demands:
        raise ConstraintError(
            "no demands in the request and no default traffic matrix configured (serve -d FILE)"
        )
    return list(ctx.demands)


def _render_files(topo: Topology, policies: list[SrPolicy], target: str | None) -> dict[str, str]:
    if target is None or target == "json":
        return {}
    return render_policy_configs(topo, policies, target)


def create_app(
    topology_path: str | Path,
    demands_path: str | Path | None = None,
    intents_path: str | Path | None = None,
) -> FastAPI:
    """Build the ASGI application serving the topology at ``topology_path``."""
    app = FastAPI(
        title="SRPCE API",
        version=__version__,
        description="Segment Routing path computation, TI-LFA analysis and failure what-if.",
    )
    app.state.ctx = _load_context(topology_path, demands_path, intents_path)

    def context(request: Request) -> Context:
        ctx: Context = request.app.state.ctx
        return ctx

    @app.exception_handler(SrpceError)
    async def _srpce_error(_request: Request, exc: SrpceError) -> JSONResponse:
        if isinstance(exc, NoPathError):
            status = 404
        elif isinstance(exc, ConstraintError):
            status = 422
        elif isinstance(exc, GenerationError):
            status = 500
        elif isinstance(exc, TopologyError):
            status = 400
        else:
            status = 400
        return JSONResponse(
            status_code=status, content={"error": type(exc).__name__, "detail": str(exc)}
        )

    @app.get("/healthz", tags=["system"])
    def healthz(request: Request) -> dict[str, Any]:
        topo = context(request).topology
        return {
            "status": "ok",
            "version": __version__,
            "topology": topo.name,
            "nodes": len(topo.nodes),
            "links": len(topo.links),
        }

    @app.get("/v1/topology", tags=["topology"])
    def get_topology(request: Request) -> dict[str, Any]:
        return topology_dict(context(request).topology)

    @app.post("/v1/topology/reload", tags=["topology"])
    def reload_topology() -> dict[str, Any]:
        """Re-read the topology, traffic matrix and intents files from disk."""
        app.state.ctx = _load_context(topology_path, demands_path, intents_path)
        topo = app.state.ctx.topology
        return {
            "status": "reloaded",
            "topology": topo.name,
            "nodes": len(topo.nodes),
            "links": len(topo.links),
        }

    @app.post("/v1/paths", tags=["paths"])
    def compute_path_endpoint(body: PathRequest, request: Request) -> dict[str, Any]:
        """Constrained shortest path with its verified segment list."""
        ctx = context(request)
        result = solve_path(
            ctx.topology,
            ctx.fib,
            body.src,
            body.dst,
            body.constraints.to_constraints(),
            ecmp=body.ecmp,
            k_limit=body.k,
        )
        return result.to_dict()

    @app.post("/v1/paths/disjoint", tags=["paths"])
    def compute_disjoint_endpoint(body: DisjointRequest, request: Request) -> dict[str, Any]:
        """Optimal link-, node- or SRLG-disjoint path pair."""
        ctx = context(request)
        result = solve_disjoint(
            ctx.topology,
            ctx.fib,
            body.src,
            body.dst,
            body.mode,
            body.constraints.to_constraints(),
            ecmp=body.ecmp,
        )
        return result.to_dict()

    @app.get("/v1/tilfa", tags=["resilience"])
    def tilfa(
        request: Request,
        protection: Literal["link", "node", "srlg"] = "link",
        plr: str | None = None,
        dst: str | None = None,
        detail: bool = False,
    ) -> dict[str, Any]:
        """TI-LFA coverage report (optionally restricted to one PLR / destination)."""
        ctx = context(request)
        report = analyze_tilfa(ctx.topology, protection, fib=ctx.fib, plr=plr, destination=dst)
        return coverage_dict(ctx.topology, report, detail=detail)

    @app.post("/v1/simulate", tags=["capacity"])
    def simulate(body: SimulateRequest, request: Request) -> dict[str, Any]:
        """Failure what-if analysis of link utilisation."""
        ctx = context(request)
        demands = _resolve_demands(ctx, body.demands)
        steering = None
        placement = None
        if body.place:
            placement = place_demands(ctx.topology, demands, max_util=body.max_util, fib=ctx.fib)
            steering = placement.steering
        report = analyze_failures(
            ctx.topology,
            demands,
            kinds=body.scenarios,
            threshold=body.threshold,
            steering=steering,
            fib=ctx.fib,
        )
        data = whatif_dict(ctx.topology, report)
        if placement is not None:
            data["placement"] = placement_dict(ctx.topology, placement)
        return data

    @app.post("/v1/place", tags=["capacity"])
    def place(body: PlaceRequest, request: Request) -> dict[str, Any]:
        """Bandwidth-aware placement of SR policies."""
        ctx = context(request)
        demands = _resolve_demands(ctx, body.demands)
        result = place_demands(
            ctx.topology, demands, max_util=body.max_util, metric=body.metric, fib=ctx.fib
        )
        data = placement_dict(ctx.topology, result)
        data["files"] = _render_files(ctx.topology, list(result.policies), body.target)
        return data

    @app.post("/v1/compile", tags=["policies"])
    def compile_policies(body: CompileRequest, request: Request) -> dict[str, Any]:
        """Compute SR policies from intents (request body, or the configured intents file)."""
        ctx = context(request)
        if body.policies is not None:
            intents = intents_from_data({"policies": body.policies}, source="request")
        elif ctx.intents:
            intents = list(ctx.intents)
        else:
            raise ConstraintError(
                "no policies in the request and no default intents configured (serve -i FILE)"
            )
        policies = compute_policies(ctx.topology, intents, fib=ctx.fib)
        return {
            "topology": ctx.topology.name,
            "policies": [policy_dict(ctx.topology, p) for p in policies],
            "files": _render_files(ctx.topology, policies, body.target),
        }

    return app
