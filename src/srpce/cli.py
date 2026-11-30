"""Command-line interface: ``srpce <command>``.

Exit codes
----------
``0`` success; ``1`` invalid input or no feasible result; ``2`` command-line usage error;
``3`` an analysis gate failed (``--fail-on-gaps`` / ``--fail-on-violation``), which makes
the tool usable as a pre-change check in CI/CD pipelines.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from . import __version__
from .cspf import Constraints
from .disjoint import DISJOINT_MODES
from .errors import SrpceError
from .generators import POLICY_TARGETS, frr, render_policy_configs, write_files
from .model import METRIC_KINDS
from .placement import place_demands
from .policy import compute_policies, load_intents
from .render import (
    coverage_dict,
    coverage_text,
    disjoint_text,
    path_text,
    placement_dict,
    placement_text,
    policies_text,
    policy_dict,
    protection_text,
    topology_dict,
    topology_dot,
    topology_mermaid,
    topology_text,
    whatif_dict,
    whatif_text,
)
from .services import solve_disjoint, solve_path
from .spf import FibCache
from .tilfa import PROTECTION_MODES, analyze_tilfa
from .topology import load_topology
from .traffic import SCENARIO_KINDS, analyze_failures, load_demands

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_GATE = 3


# ---------------------------------------------------------------- argument helpers
def _csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _csv_int(value: str) -> list[int]:
    try:
        return [int(item) for item in _csv(value)]
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"expected comma-separated integers, got {value!r}"
        ) from None


def _add_topology(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-t", "--topology", required=True, metavar="FILE", help="topology YAML file"
    )


def _add_format(parser: argparse.ArgumentParser, choices: Sequence[str] = ("text", "json")) -> None:
    parser.add_argument("--format", choices=list(choices), default="text", help="output format")


def _add_constraints(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("constraints")
    group.add_argument("--metric", choices=METRIC_KINDS, default="igp", help="metric to minimise")
    group.add_argument(
        "--bandwidth", type=float, default=0.0, metavar="MBPS", help="required bandwidth"
    )
    group.add_argument(
        "--include-any",
        type=_csv,
        default=[],
        metavar="A,B",
        help="links must carry any of these affinities",
    )
    group.add_argument(
        "--include-all",
        type=_csv,
        default=[],
        metavar="A,B",
        help="links must carry all of these affinities",
    )
    group.add_argument(
        "--exclude-any",
        type=_csv,
        default=[],
        metavar="A,B",
        help="reject links carrying any of these affinities",
    )
    group.add_argument(
        "--exclude-node", type=_csv, default=[], metavar="N1,N2", help="nodes to avoid"
    )
    group.add_argument(
        "--exclude-link", type=_csv, default=[], metavar="L1,L2", help="link ids to avoid"
    )
    group.add_argument(
        "--exclude-srlg", type=_csv_int, default=[], metavar="10,20", help="SRLGs to avoid"
    )
    group.add_argument("--via", type=_csv, default=[], metavar="N1,N2", help="ordered waypoints")
    group.add_argument("--max-hops", type=int, default=None, metavar="N", help="maximum hop count")
    group.add_argument(
        "--max-delay-us", type=int, default=None, metavar="US", help="maximum one-way delay"
    )
    group.add_argument(
        "--max-cost", type=int, default=None, metavar="N", help="maximum cost under --metric"
    )
    parser.add_argument(
        "--ecmp",
        action="store_true",
        help=(
            "allow ECMP-safe encoding "
            "(node SIDs whose every equal-cost branch satisfies the constraints)"
        ),
    )


def constraints_from_args(args: argparse.Namespace) -> Constraints:
    """Translate the shared constraint flags into a :class:`Constraints` object."""
    data: dict[str, Any] = {"metric": args.metric}
    if args.bandwidth:
        data["bandwidth_mbps"] = args.bandwidth
    for key, value in (
        ("include_any", args.include_any),
        ("include_all", args.include_all),
        ("exclude_any", args.exclude_any),
        ("exclude_nodes", args.exclude_node),
        ("exclude_links", args.exclude_link),
        ("exclude_srlgs", args.exclude_srlg),
        ("via", args.via),
    ):
        if value:
            data[key] = value
    for key, value in (
        ("max_hops", args.max_hops),
        ("max_delay_us", args.max_delay_us),
        ("max_cost", args.max_cost),
    ):
        if value is not None:
            data[key] = value
    return Constraints.from_mapping(data)


def _dump(data: Any) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False)


def _print(text: str) -> None:
    sys.stdout.write(text if text.endswith("\n") else text + "\n")


def _emit(args: argparse.Namespace, text: str, data: Any) -> None:
    _print(_dump(data) if args.format == "json" else text)


def _print_files(files: dict[str, str]) -> None:
    for name, content in sorted(files.items()):
        _print(f"# ===== {name} =====")
        _print(content)


# ------------------------------------------------------------------------ commands
def cmd_validate(args: argparse.Namespace) -> int:
    topo = load_topology(args.topology)
    degrees = {name: len(topo.out_edges(name)) for name in topo.nodes}
    _print(
        f"OK: {topo.name} is valid: {len(topo.nodes)} nodes, {len(topo.links)} links, "
        f"{len(topo.srlg_ids)} SRLG(s), SRGB {topo.srgb_start}-{topo.srgb_end}"
    )
    for name, degree in sorted(degrees.items()):
        if degree == 1:
            _print(
                f"warning: {name} has a single link; it cannot be protected against link failure"
            )
    return EXIT_OK


def cmd_show(args: argparse.Namespace) -> int:
    topo = load_topology(args.topology)
    if args.format == "json":
        _print(_dump(topology_dict(topo)))
    elif args.format == "mermaid":
        _print(topology_mermaid(topo))
    elif args.format == "dot":
        _print(topology_dot(topo))
    else:
        _print(topology_text(topo))
    return EXIT_OK


def cmd_path(args: argparse.Namespace) -> int:
    topo = load_topology(args.topology)
    constraints = constraints_from_args(args)
    result = solve_path(
        topo, FibCache(topo), args.src, args.dst, constraints, ecmp=args.ecmp, k_limit=args.k
    )
    text = path_text(result.path, result.segments, metric=constraints.metric, mode=result.mode)
    if result.forwarding_paths > 1:
        text += (
            f"\n  the segment list expands to {result.forwarding_paths} equal-cost forwarding paths"
        )
    _emit(args, f"constraints: {constraints.describe()}\n{text}", result.to_dict())
    return EXIT_OK


def cmd_disjoint(args: argparse.Namespace) -> int:
    topo = load_topology(args.topology)
    constraints = constraints_from_args(args)
    result = solve_disjoint(
        topo, FibCache(topo), args.src, args.dst, args.mode, constraints, ecmp=args.ecmp
    )
    text = disjoint_text(
        result.pair, result.primary_segments, result.secondary_segments, result.mode
    )
    _emit(args, text, result.to_dict())
    return EXIT_OK


def cmd_tilfa(args: argparse.Namespace) -> int:
    topo = load_topology(args.topology)
    fib = FibCache(topo)
    report = analyze_tilfa(topo, args.protection, fib=fib, plr=args.plr, destination=args.dst)
    focused = args.plr is not None and args.dst is not None
    if args.format == "json":
        data = coverage_dict(topo, report, detail=args.detail or focused)
        _print(_dump(data))
    elif focused:
        if not report.protections:
            _print(
                f"nothing to protect: no primary path from {args.plr} to {args.dst} "
                "uses a link of the PLR as its first hop"
            )
        for protection in report.protections:
            _print(protection_text(topo, protection))
            _print("")
    else:
        _print(coverage_text(topo, report, detail=args.detail))
    gaps = bool(report.unprotected) or bool(report.msd_violations(topo))
    if args.fail_on_gaps and gaps:
        sys.stderr.write("gate failed: unprotected destinations or MSD violations found\n")
        return EXIT_GATE
    return EXIT_OK


def cmd_simulate(args: argparse.Namespace) -> int:
    topo = load_topology(args.topology)
    demands = load_demands(args.demands, topo)
    fib = FibCache(topo)
    steering = None
    prefix = ""
    placement = None
    if args.place:
        placement = place_demands(topo, demands, max_util=args.max_util, fib=fib)
        steering = placement.steering
        prefix = (
            f"SR policies from placement in effect: {len(placement.policies)} "
            f"(target {args.max_util * 100:.0f}% per link)\n"
        )
    report = analyze_failures(
        topo,
        demands,
        kinds=args.scenarios,
        threshold=args.threshold,
        steering=steering,
        fib=fib,
    )
    if args.format == "json":
        data = whatif_dict(topo, report)
        if placement is not None:
            data["placement"] = placement_dict(topo, placement)
        _print(_dump(data))
    else:
        _print(prefix + whatif_text(topo, report, top=args.top))
    if args.fail_on_violation and report.violations:
        sys.stderr.write(
            f"gate failed: {len(report.violations)} scenario(s) violate the "
            f"{args.threshold * 100:.0f}% threshold\n"
        )
        return EXIT_GATE
    return EXIT_OK


def cmd_place(args: argparse.Namespace) -> int:
    topo = load_topology(args.topology)
    demands = load_demands(args.demands, topo)
    result = place_demands(topo, demands, max_util=args.max_util, metric=args.metric)
    if args.format == "json":
        _print(_dump(placement_dict(topo, result)))
    else:
        _print(placement_text(topo, result))
    if args.target:
        files = render_policy_configs(topo, result.policies, args.target)
        if args.out:
            written = write_files(files, args.out)
            _print(f"\nwrote {len(written)} file(s) to {args.out}")
        elif args.format == "text":
            _print("")
            _print_files(files)
    return EXIT_OK


def cmd_compile(args: argparse.Namespace) -> int:
    topo = load_topology(args.topology)
    policies = compute_policies(topo, load_intents(args.intents))
    if args.target == "json":
        _print(_dump({"topology": topo.name, "policies": [policy_dict(topo, p) for p in policies]}))
    elif args.target == "text":
        _print(policies_text(policies))
    else:
        files = render_policy_configs(topo, policies, args.target)
        if args.out:
            written = write_files(files, args.out)
            _print(f"wrote {len(written)} file(s) to {args.out}")
        else:
            _print_files(files)
    return EXIT_OK


def cmd_underlay(args: argparse.Namespace) -> int:
    topo = load_topology(args.topology)
    policies = compute_policies(topo, load_intents(args.intents)) if args.intents else []
    options = frr.FrrOptions(
        isis_instance=args.isis_instance,
        area=args.area,
        ti_lfa=not args.no_ti_lfa,
        node_protection=args.node_protection,
    )
    files = frr.render_underlay(topo, policies, options)
    written = frr.write_underlay(files, args.out)
    _print(f"wrote {len(written)} file(s) for {len(files)} node(s) to {args.out}")
    if policies:
        _print(f"embedded {len(policies)} SR policies at their head-ends")
    if args.clab:
        clab = Path(args.clab)
        clab.parent.mkdir(parents=True, exist_ok=True)
        configs_dir = Path(os.path.relpath(Path(args.out), clab.parent)).as_posix()
        clab.write_text(
            frr.render_containerlab(
                topo,
                lab_name=args.lab_name,
                image=args.image,
                configs_dir=configs_dir,
                file_name=clab.name,
            ),
            encoding="utf-8",
        )
        _print(f"wrote containerlab topology {clab}")
    if args.verify_script:
        script = Path(args.verify_script)
        script.parent.mkdir(parents=True, exist_ok=True)
        clab_name = Path(args.clab).name if args.clab else "srpce-lab.clab.yml"
        script.write_text(
            frr.render_verify_script(topo, policies, lab_name=args.lab_name, clab_file=clab_name),
            encoding="utf-8",
        )
        script.chmod(0o755)
        _print(f"wrote verification script {script}")
    return EXIT_OK


def cmd_serve(args: argparse.Namespace) -> int:
    try:
        import uvicorn

        from .api import create_app
    except ImportError as exc:
        raise SrpceError(
            f"the REST API needs extra dependencies ({exc}); install with: pip install 'srpce[api]'"
        ) from exc
    app = create_app(args.topology, args.demands, args.intents)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return EXIT_OK


# ---------------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="srpce",
        description="Segment Routing path computation engine and TI-LFA resilience planner.",
    )
    parser.add_argument("--version", action="version", version=f"srpce {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="<command>")

    def add(
        name: str, handler: Callable[[argparse.Namespace], int], help_text: str
    ) -> argparse.ArgumentParser:
        command = sub.add_parser(name, help=help_text, description=help_text)
        command.set_defaults(handler=handler)
        return command

    p = add("validate", cmd_validate, "validate a topology file")
    _add_topology(p)

    p = add("show", cmd_show, "print a topology (text, JSON, Mermaid or Graphviz DOT)")
    _add_topology(p)
    _add_format(p, ("text", "json", "mermaid", "dot"))

    p = add("path", cmd_path, "compute a constrained path and its segment list")
    _add_topology(p)
    p.add_argument("src")
    p.add_argument("dst")
    p.add_argument(
        "--k",
        type=int,
        default=64,
        metavar="N",
        help="candidate paths to examine for path-level limits",
    )
    _add_constraints(p)
    _add_format(p)

    p = add("disjoint", cmd_disjoint, "compute an optimal link/node/SRLG-disjoint path pair")
    _add_topology(p)
    p.add_argument("src")
    p.add_argument("dst")
    p.add_argument("--mode", choices=DISJOINT_MODES, default="link", help="disjointness criterion")
    _add_constraints(p)
    _add_format(p)

    p = add("tilfa", cmd_tilfa, "analyse TI-LFA protection coverage")
    _add_topology(p)
    p.add_argument(
        "--protection", choices=PROTECTION_MODES, default="link", help="protected element"
    )
    p.add_argument("--plr", help="restrict to one point of local repair")
    p.add_argument("--dst", help="restrict to one destination (with --plr: explain the repair)")
    p.add_argument("--detail", action="store_true", help="list every protection entry")
    p.add_argument(
        "--fail-on-gaps",
        action="store_true",
        help="exit 3 on unprotected destinations or MSD violations",
    )
    _add_format(p)

    p = add("simulate", cmd_simulate, "failure what-if analysis of link utilisation")
    _add_topology(p)
    p.add_argument(
        "-d", "--demands", required=True, metavar="FILE", help="traffic matrix YAML file"
    )
    p.add_argument(
        "--scenarios",
        type=_csv,
        default=list(SCENARIO_KINDS),
        metavar="KINDS",
        help="comma-separated: link,node,srlg",
    )
    p.add_argument(
        "--threshold", type=float, default=0.8, help="utilisation ratio considered overloaded"
    )
    p.add_argument(
        "--place",
        action="store_true",
        help="steer demands with placement-generated SR policies first",
    )
    p.add_argument(
        "--max-util", type=float, default=0.6, help="placement target when --place is used"
    )
    p.add_argument(
        "--top", type=int, default=None, metavar="N", help="show only the N worst scenarios"
    )
    p.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="exit 3 if any scenario violates the threshold",
    )
    _add_format(p)

    p = add("place", cmd_place, "steer demands onto SR policies to relieve overloaded links")
    _add_topology(p)
    p.add_argument(
        "-d", "--demands", required=True, metavar="FILE", help="traffic matrix YAML file"
    )
    p.add_argument(
        "--max-util", type=float, default=0.8, help="per-link utilisation target (ratio)"
    )
    p.add_argument(
        "--metric", choices=METRIC_KINDS, default="igp", help="metric used to pick paths"
    )
    p.add_argument("--target", choices=POLICY_TARGETS, help="also render device configuration")
    p.add_argument("--out", metavar="DIR", help="write rendered configuration files here")
    _add_format(p)

    p = add("compile", cmd_compile, "compute SR policies from intents and render configuration")
    _add_topology(p)
    p.add_argument(
        "-i", "--intents", required=True, metavar="FILE", help="policy intents YAML file"
    )
    p.add_argument(
        "--target", choices=("text", "json", *POLICY_TARGETS), default="text", help="output"
    )
    p.add_argument("--out", metavar="DIR", help="write rendered configuration files here")

    p = add("underlay", cmd_underlay, "generate the full FRRouting lab configuration")
    _add_topology(p)
    p.add_argument(
        "-o", "--out", required=True, metavar="DIR", help="output directory (one folder per node)"
    )
    p.add_argument(
        "-i", "--intents", metavar="FILE", help="embed the compiled SR policies at their head-ends"
    )
    p.add_argument("--isis-instance", default="CORE", help="IS-IS instance tag")
    p.add_argument("--area", default="49.0001", help="IS-IS area address")
    p.add_argument("--no-ti-lfa", action="store_true", help="do not enable TI-LFA on interfaces")
    p.add_argument("--node-protection", action="store_true", help="enable TI-LFA node protection")
    p.add_argument("--clab", metavar="FILE", help="also write the containerlab topology file")
    p.add_argument("--lab-name", default="srpce-lab", help="containerlab lab name")
    p.add_argument("--image", default=frr.DEFAULT_FRR_IMAGE, help="FRR container image for the lab")
    p.add_argument("--verify-script", metavar="FILE", help="also write the lab verification script")

    p = add("serve", cmd_serve, "run the REST API")
    _add_topology(p)
    p.add_argument(
        "-d",
        "--demands",
        metavar="FILE",
        help="default traffic matrix for /v1/simulate and /v1/place",
    )
    p.add_argument("-i", "--intents", metavar="FILE", help="default intents for /v1/compile")
    p.add_argument("--host", default="127.0.0.1", help="bind address")
    p.add_argument("--port", type=int, default=8080, help="TCP port")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point of the ``srpce`` command."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except SrpceError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return EXIT_ERROR
    except BrokenPipeError:  # pragma: no cover - e.g. `srpce show | head`
        return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
