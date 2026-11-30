"""FRRouting generator: IS-IS + SR-MPLS + TI-LFA underlay and ``pathd`` SR-TE policies.

The generated ``frr.conf`` files are validated against FRR's own CLI parser
(``vtysh --dryrun``) by the test-suite when FRR is installed and by the CI pipeline.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ..errors import GenerationError
from ..model import Topology
from ..policy import SrPolicy
from ..topology import NAME_RE, ip_only
from .common import (
    isis_net,
    policies_for_headend,
    policy_context,
    render_template,
)

_AREA_RE = re.compile(r"^[0-9a-fA-F]{2}(\.[0-9a-fA-F]{4})+$")

FRR_FILES = ("frr.conf", "daemons", "vtysh.conf")

#: Container image used by the generated containerlab topology (override with ``--image``).
DEFAULT_FRR_IMAGE = "quay.io/frrouting/frr:10.3.1"

_SYSCTL_SAFE_IFACE = re.compile(r"^[A-Za-z0-9_-]+$")
_LAB_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")


@dataclass(frozen=True)
class FrrOptions:
    """Knobs of the generated FRR underlay."""

    isis_instance: str = "CORE"
    area: str = "49.0001"
    ti_lfa: bool = True
    node_protection: bool = False
    hello_interval: int = 1
    hello_multiplier: int = 3

    def validate(self) -> None:
        if not NAME_RE.match(self.isis_instance):
            raise GenerationError(f"invalid IS-IS instance name {self.isis_instance!r}")
        if not _AREA_RE.match(self.area):
            raise GenerationError(
                f"invalid IS-IS area {self.area!r}; expected an AFI followed by one or more "
                "4-hex-digit groups, e.g. 49.0001"
            )
        if not 1 <= self.hello_interval <= 600:
            raise GenerationError("hello_interval must be within 1..600 seconds")
        if not 2 <= self.hello_multiplier <= 100:
            raise GenerationError("hello_multiplier must be within 2..100")


def _natural_key(text: str) -> list[object]:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", text)]


def render_policies(topo: Topology, policies: Sequence[SrPolicy], headend: str) -> str:
    """The ``segment-routing traffic-eng`` block for the policies hosted on ``headend``."""
    topo.node(headend)
    hosted = policies_for_headend(policies, headend)
    return render_template(
        "frr_policies.conf.j2",
        {"policies": [policy_context(topo, policy) for policy in hosted]},
    )


def render_node(
    topo: Topology,
    node_name: str,
    policies: Sequence[SrPolicy] = (),
    options: FrrOptions | None = None,
) -> dict[str, str]:
    """Render ``frr.conf``, ``daemons`` and ``vtysh.conf`` for one router."""
    opts = options if options is not None else FrrOptions()
    opts.validate()
    node = topo.node(node_name)
    edges = sorted(topo.out_edges(node_name), key=lambda e: _natural_key(e.src_if))
    interfaces = [
        {
            "name": edge.src_if,
            "address": edge.src_ip,
            "metric": edge.igp_metric,
            "description": f"{edge.link_id} to {edge.dst}:{edge.dst_if}",
        }
        for edge in edges
    ]
    adjacency_lsps = [
        {
            "label": edge.adj_sid,
            "nexthop": ip_only(edge.dst_ip),
            "comment": (
                f"adjacency SID {edge.adj_sid}: {edge.src}:{edge.src_if} -> {edge.dst} "
                f"({edge.link_id})"
            ),
        }
        for edge in sorted(edges, key=lambda e: e.adj_sid)
    ]
    ti_lfa_command = ""
    if opts.ti_lfa:
        ti_lfa_command = "isis fast-reroute ti-lfa" + (
            " node-protection" if opts.node_protection else ""
        )
    hosted = policies_for_headend(policies, node_name)
    frr_conf = render_template(
        "frr_node.conf.j2",
        {
            "topology": topo.name,
            "hostname": node.name,
            "role": node.role,
            "router_id": node.router_id,
            "isis": opts.isis_instance,
            "net": isis_net(node.router_id, opts.area),
            "srgb_start": topo.srgb_start,
            "srgb_end": topo.srgb_end,
            "msd": node.msd,
            "sid_index": node.sid_index,
            "hello_interval": opts.hello_interval,
            "hello_multiplier": opts.hello_multiplier,
            "ti_lfa_command": ti_lfa_command,
            "interfaces": interfaces,
            "adj_lsps": adjacency_lsps,
            "policies": [policy_context(topo, policy) for policy in hosted],
        },
    )
    return {
        "frr.conf": frr_conf,
        "daemons": render_template("frr_daemons.j2", {}),
        "vtysh.conf": "service integrated-vtysh-config\n",
    }


def render_underlay(
    topo: Topology,
    policies: Sequence[SrPolicy] = (),
    options: FrrOptions | None = None,
) -> dict[str, dict[str, str]]:
    """Render the complete configuration set: ``{node: {filename: content}}``."""
    return {name: render_node(topo, name, policies, options) for name in sorted(topo.nodes)}


def write_underlay(files: dict[str, dict[str, str]], out_dir: str | Path) -> list[Path]:
    """Write ``render_underlay`` output below ``out_dir/<node>/`` and return the paths."""
    written: list[Path] = []
    root = Path(out_dir)
    for node, contents in sorted(files.items()):
        directory = root / node
        directory.mkdir(parents=True, exist_ok=True)
        for filename, text in sorted(contents.items()):
            target = directory / filename
            target.write_text(text, encoding="utf-8")
            written.append(target)
    return written


def render_containerlab(
    topo: Topology,
    *,
    lab_name: str = "srpce-lab",
    image: str = DEFAULT_FRR_IMAGE,
    configs_dir: str = "configs",
    file_name: str = "srpce-lab.clab.yml",
) -> str:
    """Render the containerlab topology file that boots one FRR container per router."""
    if not _LAB_NAME_RE.match(lab_name):
        raise GenerationError(f"invalid lab name {lab_name!r}; expected {_LAB_NAME_RE.pattern}")
    if not image or any(ch.isspace() for ch in image):
        raise GenerationError(f"invalid container image reference {image!r}")
    nodes = []
    for name in sorted(topo.nodes):
        interfaces = sorted({edge.src_if for edge in topo.out_edges(name)}, key=_natural_key)
        for interface in interfaces:
            if not _SYSCTL_SAFE_IFACE.match(interface):
                raise GenerationError(
                    f"interface {interface!r} on {name} cannot be used in the lab "
                    "(only letters, digits, '_' and '-' are allowed)"
                )
        nodes.append({"name": name, "interfaces": interfaces})
    links = [
        {
            "id": link.id,
            "a": f"{link.a}:{link.forward.src_if}",
            "b": f"{link.b}:{link.reverse.src_if}",
        }
        for link in topo.links.values()
    ]
    return render_template(
        "containerlab.yml.j2",
        {
            "lab_name": lab_name,
            "image": image,
            "configs_dir": configs_dir,
            "file_name": file_name,
            "nodes": nodes,
            "links": links,
        },
    )


def render_verify_script(
    topo: Topology,
    policies: Sequence[SrPolicy] = (),
    *,
    lab_name: str = "srpce-lab",
    clab_file: str = "srpce-lab.clab.yml",
) -> str:
    """Render the bash script that checks adjacencies, node SIDs and policies in the lab."""
    if not _LAB_NAME_RE.match(lab_name):
        raise GenerationError(f"invalid lab name {lab_name!r}; expected {_LAB_NAME_RE.pattern}")
    return render_template(
        "lab_verify.sh.j2",
        {
            "lab_name": lab_name,
            "clab_file": clab_file,
            "nodes": [
                {"name": name, "degree": len(topo.out_edges(name))} for name in sorted(topo.nodes)
            ],
            "sids": [{"node": name, "label": topo.label(name)} for name in sorted(topo.nodes)],
            "policies": [
                {"headend": policy.headend, "name": policy.name}
                for policy in sorted(policies, key=lambda p: (p.headend, p.name))
            ],
        },
    )
