"""Human-readable and machine-readable renderings of SRPCE results.

Every ``*_text`` function returns a plain-text report for terminals; every ``*_dict``
function returns JSON-serialisable data (used by ``--format json`` and the REST API).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from .cspf import Constraints
from .disjoint import DisjointPair
from .model import Path, Topology
from .placement import PlacementResult
from .policy import SrPolicy
from .segments import EncodeMode, NodeSegment, Segment, SidList, segment_labels
from .tilfa import (
    STATUS_ECMP,
    STATUS_REPAIR,
    CoverageReport,
    Protection,
)
from .traffic import ScenarioResult, WhatIfReport, rank_key


# ------------------------------------------------------------------------- helpers
def table(headers: Sequence[str], rows: Sequence[Sequence[object]], align: str = "") -> str:
    """Render a fixed-width text table. ``align`` holds one of ``l``/``r`` per column."""
    cells = [[str(cell) for cell in row] for row in rows]
    widths = [len(header) for header in headers]
    for row in cells:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))

    def fmt(row: Sequence[str]) -> str:
        parts = []
        for index, cell in enumerate(row):
            right = index < len(align) and align[index] == "r"
            parts.append(cell.rjust(widths[index]) if right else cell.ljust(widths[index]))
        return "  ".join(parts).rstrip()

    lines = [fmt(list(headers)), fmt(["-" * width for width in widths])]
    lines.extend(fmt(row) for row in cells)
    return "\n".join(lines)


def pct(ratio: float) -> str:
    return f"{ratio * 100:.1f}%"


def bandwidth_label(mbps: float) -> str:
    """Compact capacity label: ``100G``, ``2.5G`` or ``500M``."""
    if mbps >= 1000:
        gbps = mbps / 1000
        return f"{gbps:g}G"
    return f"{mbps:g}M"


def sid_list_text(segments: Sequence[Segment]) -> str:
    return "[" + ", ".join(str(label) for label in segment_labels(segments)) + "]"


def _round(value: float, digits: int = 4) -> float:
    return round(value, digits)


# ---------------------------------------------------------------------- segments/paths
def segment_dict(segment: Segment) -> dict[str, Any]:
    if isinstance(segment, NodeSegment):
        return {"type": "node", "node": segment.node, "label": segment.label}
    return {
        "type": "adjacency",
        "node": segment.node,
        "neighbor": segment.neighbor,
        "edge": segment.edge_id,
        "label": segment.label,
    }


def sid_list_dict(segments: Sequence[Segment]) -> list[dict[str, Any]]:
    return [segment_dict(segment) for segment in segments]


def path_dict(path: Path, metric: str = "igp") -> dict[str, Any]:
    return {
        "nodes": list(path.nodes),
        "edges": list(path.edge_ids),
        "hops": path.hops,
        "cost": path.cost(metric),
        "metric": metric,
        "igp_cost": path.cost("igp"),
        "te_cost": path.cost("te"),
        "delay_us": path.delay_us,
        "bottleneck_mbps": path.bottleneck_mbps,
        "srlgs": sorted(path.srlgs),
    }


def path_text(
    path: Path,
    segments: SidList,
    *,
    metric: str,
    mode: EncodeMode,
    heading: str = "",
    indent: str = "",
) -> str:
    """Multi-line description of a path and its segment list."""
    lines = []
    if heading:
        lines.append(f"{indent}{heading}")
    lines.append(f"{indent}{path.describe()}")
    lines.append(
        f"{indent}  cost {path.cost(metric)} ({metric}); igp {path.cost('igp')}, "
        f"delay {path.delay_us}us, {path.hops} hops, "
        f"bottleneck {bandwidth_label(path.bottleneck_mbps)}"
    )
    lines.append(
        f"{indent}  segment list ({mode.value}, {len(segments)} label(s)): "
        f"{sid_list_text(segments)}"
    )
    for index, segment in enumerate(segments, start=1):
        lines.append(f"{indent}    {index}. {segment.describe()}")
    return "\n".join(lines)


def disjoint_text(
    pair: DisjointPair, primary_sl: SidList, secondary_sl: SidList, mode: EncodeMode
) -> str:
    status = (
        "optimal" if pair.optimal else f"best of {pair.candidates_examined} candidates (bounded)"
    )
    header = f"{pair.mode}-disjoint pair, total {pair.metric} cost {pair.total_cost} ({status})"
    return "\n".join(
        [
            header,
            path_text(
                pair.primary,
                primary_sl,
                metric=pair.metric,
                mode=mode,
                heading="primary:",
                indent="",
            ),
            path_text(
                pair.secondary,
                secondary_sl,
                metric=pair.metric,
                mode=mode,
                heading="secondary:",
                indent="",
            ),
        ]
    )


# --------------------------------------------------------------------------- policies
def policy_dict(topo: Topology, policy: SrPolicy) -> dict[str, Any]:
    return {
        "name": policy.name,
        "headend": policy.headend,
        "endpoint": policy.endpoint,
        "endpoint_address": topo.node(policy.endpoint).router_id,
        "color": policy.color,
        "binding_sid": policy.binding_sid,
        "bandwidth_mbps": policy.bandwidth_mbps,
        "candidate_paths": [
            {
                "name": cand.name,
                "preference": cand.preference,
                "kind": cand.kind,
                "metric": cand.metric,
                "encode_mode": cand.mode.value,
                "cost": cand.cost,
                "path": path_dict(cand.path, cand.metric),
                "labels": cand.labels,
                "segments": sid_list_dict(cand.segments),
            }
            for cand in policy.candidates
        ],
    }


def policies_text(policies: Sequence[SrPolicy]) -> str:
    blocks = []
    for policy in policies:
        reserved = bandwidth_label(policy.bandwidth_mbps) if policy.bandwidth_mbps else "none"
        lines = [
            f"policy {policy.name}  {policy.headend} -> {policy.endpoint}  color {policy.color}  "
            f"bsid {policy.binding_sid}  reserved bandwidth {reserved}"
        ]
        for cand in policy.candidates:
            lines.append(
                f"  [{cand.preference:>3}] {cand.name:<12} {cand.metric}={cand.cost:<6} "
                f"{cand.path.describe()}"
            )
            note = (
                "  (ecmp-safe: every equal-cost path)" if cand.mode is EncodeMode.ECMP_SAFE else ""
            )
            lines.append(f"        labels {sid_list_text(cand.segments)}{note}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


# ------------------------------------------------------------------------------ TI-LFA
def protection_dict(topo: Topology, protection: Protection) -> dict[str, Any]:
    return {
        "plr": protection.plr,
        "protected_edge": protection.protected_edge,
        "protected_link": topo.edge(protection.protected_edge).link_id,
        "destination": protection.destination,
        "requested_mode": protection.requested_mode,
        "applied_mode": protection.applied_mode,
        "status": protection.status,
        "repair_type": protection.repair_type,
        "depth": protection.depth,
        "repair": sid_list_dict(protection.repair),
        "repair_labels": segment_labels(protection.repair),
        "backup_edges": list(protection.backup_edges),
        "backup_path": list(protection.backup_path),
        "primary_cost": protection.primary_cost,
        "backup_cost": protection.backup_cost,
        "stretch": protection.stretch,
        "reason": protection.reason,
    }


def coverage_dict(
    topo: Topology, report: CoverageReport, *, detail: bool = False
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "topology": report.topology,
        "mode": report.mode,
        "total": report.total,
        "repaired": report.repaired,
        "ecmp": report.ecmp,
        "unprotected": len(report.unprotected),
        "coverage_pct": _round(report.coverage_pct, 2),
        "depth_histogram": {str(k): v for k, v in report.depth_histogram.items()},
        "max_depth": report.max_depth,
        "average_depth": _round(report.average_depth, 3),
        "average_stretch": _round(report.average_stretch, 3),
        "repair_types": report.type_histogram,
        "msd_violations": [protection_dict(topo, p) for p in report.msd_violations(topo)],
        "unprotected_destinations": [protection_dict(topo, p) for p in report.unprotected],
    }
    if detail:
        data["protections"] = [protection_dict(topo, p) for p in report.protections]
    return data


def coverage_text(topo: Topology, report: CoverageReport, *, detail: bool = False) -> str:
    depth = ", ".join(
        f"{length} label{'s' if length != 1 else ''}: {count}"
        for length, count in report.depth_histogram.items()
    )
    types = ", ".join(f"{name}: {count}" for name, count in report.type_histogram.items())
    violations = report.msd_violations(topo)
    lines = [
        f"TI-LFA {report.mode}-protection analysis: {report.topology}",
        f"  (PLR, protected link, destination) triples : {report.total}",
        f"  repaired with a segment list               : {report.repaired}",
        f"  protected by an ECMP alternative           : {report.ecmp}",
        f"  unprotected                                : {len(report.unprotected)}",
        f"  coverage                                   : {report.coverage_pct:.1f}%",
        f"  repair depth                               : {depth or '-'}"
        f"  (avg {report.average_depth:.2f}, max {report.max_depth})",
        f"  repair shapes                              : {types or '-'}",
        f"  average backup-path stretch                : +{report.average_stretch:.1f} IGP cost",
        f"  MSD violations                             : {len(violations)}",
    ]
    for protection in report.unprotected:
        lines.append(
            f"  ! unprotected: {protection.plr} {protection.protected_edge} -> "
            f"{protection.destination} ({protection.reason})"
        )
    for protection in violations:
        lines.append(
            f"  ! MSD exceeded: {protection.plr} {protection.protected_edge} -> "
            f"{protection.destination} needs {protection.depth} labels "
            f"(limit {topo.node(protection.plr).msd})"
        )
    if detail:
        rows = []
        for p in report.protections:
            rows.append(
                (
                    p.plr,
                    p.protected_edge,
                    p.destination,
                    p.status,
                    p.repair_type,
                    " ".join(str(label) for label in segment_labels(p.repair)) or "-",
                    "->".join(p.backup_path) if p.backup_path else "(ecmp)",
                    f"+{p.stretch}" if p.status == STATUS_REPAIR else "-",
                )
            )
        lines.append("")
        lines.append(
            table(
                [
                    "plr",
                    "protected edge",
                    "dest",
                    "status",
                    "shape",
                    "repair labels",
                    "backup path",
                    "stretch",
                ],
                rows,
                align="lllllllr",
            )
        )
    return "\n".join(lines)


def protection_text(topo: Topology, protection: Protection) -> str:
    """Detailed explanation of one protection entry."""
    edge = topo.edge(protection.protected_edge)
    lines = [
        f"PLR {protection.plr}, protected link {edge.link_id} ({edge}), destination "
        f"{protection.destination}, {protection.applied_mode} protection",
        f"  primary IGP cost {protection.primary_cost}",
    ]
    if protection.status == STATUS_ECMP:
        lines.append(
            f"  protected by ECMP alternative next hop(s): {', '.join(protection.backup_edges)}"
        )
    elif protection.status == STATUS_REPAIR:
        lines.append(
            f"  post-convergence path {'->'.join(protection.backup_path)} "
            f"(cost {protection.backup_cost}, +{protection.stretch})"
        )
        lines.append(
            f"  repair list ({protection.repair_type}, {protection.depth} label(s)): "
            f"{sid_list_text(protection.repair)}"
        )
        for index, segment in enumerate(protection.repair, start=1):
            lines.append(f"    {index}. {segment.describe()}")
        lines.append("  followed by the original destination node SID (already in the packet)")
    else:
        lines.append(f"  UNPROTECTED: {protection.reason}")
    return "\n".join(lines)


# -------------------------------------------------------------------------- what-if
def scenario_dict(topo: Topology, result: ScenarioResult) -> dict[str, Any]:
    top = sorted(result.utilization.items(), key=lambda item: rank_key(item[1], item[0]))[:5]
    return {
        "name": result.name,
        "kind": result.kind,
        "max_utilization": _round(result.max_utilization),
        "worst_edge": result.worst_edge,
        "overloaded": [{"edge": e, "utilization": _round(u)} for e, u in result.overloaded],
        "top_links": [{"edge": e, "utilization": _round(u)} for e, u in top],
        "unroutable": list(result.unroutable),
        "excluded": list(result.excluded),
        "fallbacks": list(result.fallbacks),
        "violated": result.violated,
    }


def whatif_dict(topo: Topology, report: WhatIfReport) -> dict[str, Any]:
    worst = report.worst
    return {
        "topology": report.topology,
        "threshold": report.threshold,
        "baseline": scenario_dict(topo, report.baseline),
        "scenarios": [scenario_dict(topo, s) for s in report.scenarios],
        "violations": len(report.violations),
        "worst": worst.name if worst is not None else None,
    }


def whatif_text(topo: Topology, report: WhatIfReport, *, top: int | None = None) -> str:
    base = report.baseline
    lines = [
        f"Failure what-if analysis: {report.topology} (threshold {pct(report.threshold)})",
        f"Baseline: max utilisation {pct(base.max_utilization)} on "
        f"{topo.edge(base.worst_edge) if base.worst_edge else '-'}; "
        f"{len(base.overloaded)} link(s) above threshold",
    ]
    ranked = sorted(report.scenarios, key=lambda s: rank_key(s.max_utilization, s.name))
    shown = ranked if top is None else ranked[:top]
    rows = [
        (
            s.name,
            pct(s.max_utilization),
            str(topo.edge(s.worst_edge)) if s.worst_edge else "-",
            len(s.overloaded),
            len(s.unroutable),
            len(s.excluded),
            len(s.fallbacks),
        )
        for s in shown
    ]
    lines.append("")
    lines.append(
        table(
            [
                "scenario",
                "max util",
                "worst link",
                "overloaded",
                "unroutable",
                "excluded",
                "fallback",
            ],
            rows,
            align="lrlrrrr",
        )
    )
    if top is not None and len(ranked) > top:
        lines.append(f"... {len(ranked) - top} more scenario(s) not shown")
    worst = report.worst
    lines.append("")
    lines.append(
        f"{len(report.violations)} of {len(report.scenarios)} scenarios violate the "
        f"{pct(report.threshold)} threshold"
        + (f"; worst: {worst.name} at {pct(worst.max_utilization)}" if worst is not None else "")
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------- placement
def placement_dict(topo: Topology, result: PlacementResult) -> dict[str, Any]:
    return {
        "topology": result.topology,
        "max_util": result.max_util,
        "baseline": scenario_dict(topo, result.baseline),
        "optimized": scenario_dict(topo, result.optimized),
        "improved": result.improved,
        "unresolved": [str(topo.edge(e)) for e in result.unresolved],
        "steering": {demand: policy.name for demand, policy in sorted(result.steering.items())},
        "policies": [policy_dict(topo, p) for p in result.policies],
    }


def placement_text(topo: Topology, result: PlacementResult) -> str:
    lines = [
        f"Bandwidth-aware placement: {result.topology} (target {pct(result.max_util)} per link)",
        f"  before: max utilisation {pct(result.baseline.max_utilization)}, "
        f"{len(result.baseline.overloaded)} link(s) above target",
        f"  after : max utilisation {pct(result.optimized.max_utilization)}, "
        f"{len(result.optimized.overloaded)} link(s) above target",
        f"  steered demands / SR policies: {len(result.policies)}",
    ]
    if result.steering:
        lines.append("")
        lines.append(policies_text(result.policies))
        lines.append("")
        lines.append(
            "steering: "
            + ", ".join(
                f"{demand} -> {policy.name}" for demand, policy in sorted(result.steering.items())
            )
        )
    if result.unresolved:
        lines.append("")
        lines.append(
            "could not relieve: "
            + ", ".join(str(topo.edge(e)) for e in result.unresolved)
            + " (add capacity or relax the target)"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------- topology
def topology_dict(topo: Topology) -> dict[str, Any]:
    return {
        "name": topo.name,
        "srgb": {"start": topo.srgb_start, "end": topo.srgb_end},
        "nodes": [
            {
                "name": n.name,
                "router_id": n.router_id,
                "sid_index": n.sid_index,
                "label": topo.label(n.name),
                "role": n.role,
                "msd": n.msd,
                "site": n.site,
            }
            for n in topo.nodes.values()
        ],
        "links": [
            {
                "id": link.id,
                "a": {
                    "node": link.a,
                    "interface": link.forward.src_if,
                    "adj_sid": link.forward.adj_sid,
                },
                "b": {
                    "node": link.b,
                    "interface": link.reverse.src_if,
                    "adj_sid": link.reverse.adj_sid,
                },
                "subnet": link.subnet,
                "igp_metric": link.forward.igp_metric,
                "te_metric": link.forward.te_metric,
                "delay_us": link.forward.delay_us,
                "bandwidth_mbps": link.forward.bandwidth_mbps,
                "affinity": sorted(link.forward.affinity),
                "srlg": sorted(link.forward.srlgs),
            }
            for link in topo.links.values()
        ],
    }


def topology_text(topo: Topology) -> str:
    lines = [
        f"Topology {topo.name}: {len(topo.nodes)} nodes, {len(topo.links)} links "
        f"({len(topo.edges)} directed edges), SRGB {topo.srgb_start}-{topo.srgb_end}, "
        f"{len(topo.srlg_ids)} SRLG(s)",
        f"Affinities: {', '.join(topo.affinity_names) or '-'}",
        "",
        table(
            ["node", "role", "router-id", "sid", "label", "msd", "site"],
            [
                (n.name, n.role, n.router_id, n.sid_index, topo.label(n.name), n.msd, n.site or "-")
                for n in topo.nodes.values()
            ],
            align="lllrrrl",
        ),
        "",
        table(
            ["link", "a", "b", "subnet", "igp", "te", "delay_us", "bandwidth", "affinity", "srlg"],
            [
                (
                    link.id,
                    f"{link.a}:{link.forward.src_if}",
                    f"{link.b}:{link.reverse.src_if}",
                    link.subnet,
                    link.forward.igp_metric,
                    link.forward.te_metric,
                    link.forward.delay_us,
                    bandwidth_label(link.forward.bandwidth_mbps),
                    ",".join(sorted(link.forward.affinity)) or "-",
                    ",".join(str(s) for s in sorted(link.forward.srlgs)) or "-",
                )
                for link in topo.links.values()
            ],
            align="lllrrrrrll",
        ),
    ]
    return "\n".join(lines)


_ID_CLEAN = re.compile(r"[^A-Za-z0-9]")


def _mermaid_id(name: str) -> str:
    return "n_" + _ID_CLEAN.sub("_", name)


def topology_mermaid(topo: Topology) -> str:
    """Mermaid ``graph LR`` source (renders natively on GitHub)."""
    lines = ["graph LR"]
    for node in topo.nodes.values():
        text = f"{node.name}<br/>{node.router_id}<br/>SID {topo.label(node.name)}"
        mid = _mermaid_id(node.name)
        lines.append(f'  {mid}(["{text}"])' if node.role == "PE" else f'  {mid}["{text}"]')
    for link in topo.links.values():
        label = (
            f"{link.id}: {link.forward.igp_metric} / {bandwidth_label(link.forward.bandwidth_mbps)}"
        )
        if link.forward.srlgs:
            label += " / SRLG " + ",".join(str(s) for s in sorted(link.forward.srlgs))
        lines.append(f'  {_mermaid_id(link.a)} ---|"{label}"| {_mermaid_id(link.b)}')
    return "\n".join(lines)


def topology_dot(topo: Topology) -> str:
    """Graphviz DOT source."""
    lines = [f'graph "{topo.name}" {{', "  rankdir=LR;", '  node [fontname="Helvetica"];']
    for node in topo.nodes.values():
        shape = "ellipse" if node.role == "PE" else "box"
        text = f"{node.name}\\n{node.router_id}\\nSID {topo.label(node.name)}"
        lines.append(f'  "{node.name}" [shape={shape}, label="{text}"];')
    for link in topo.links.values():
        capacity = bandwidth_label(link.forward.bandwidth_mbps)
        label = f"{link.id}\\n{link.forward.igp_metric} / {capacity}"
        lines.append(f'  "{link.a}" -- "{link.b}" [label="{label}"];')
    lines.append("}")
    return "\n".join(lines)


def constraints_dict(constraints: Constraints) -> dict[str, Any]:
    return {
        "metric": constraints.metric,
        "bandwidth_mbps": constraints.bandwidth_mbps,
        "include_any": sorted(constraints.include_any),
        "include_all": sorted(constraints.include_all),
        "exclude_any": sorted(constraints.exclude_any),
        "exclude_nodes": sorted(constraints.exclude_nodes),
        "exclude_links": sorted(constraints.exclude_links),
        "exclude_srlgs": sorted(constraints.exclude_srlgs),
        "via": list(constraints.via),
        "max_hops": constraints.max_hops,
        "max_delay_us": constraints.max_delay_us,
        "max_cost": constraints.max_cost,
    }
