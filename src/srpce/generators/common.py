"""Shared helpers for the configuration generators."""

from __future__ import annotations

import ipaddress
from collections.abc import Sequence
from functools import lru_cache
from typing import Any

from jinja2 import Environment, PackageLoader, StrictUndefined, TemplateError

from .. import __version__
from ..errors import GenerationError
from ..model import Topology
from ..policy import SrPolicy
from ..segments import EncodeMode, NodeSegment

#: SID-list entries are numbered in steps of ten so entries can be inserted by hand later.
INDEX_STEP = 10


@lru_cache(maxsize=1)
def environment() -> Environment:
    """Jinja environment: strict (no silent blanks) and whitespace-trimmed for config text."""
    return Environment(
        loader=PackageLoader("srpce.generators", "templates"),
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
        autoescape=False,  # device configuration, not HTML
    )


def render_template(name: str, context: dict[str, Any]) -> str:
    """Render template ``name`` with ``context``."""
    try:
        return environment().get_template(name).render(version=__version__, **context)
    except TemplateError as exc:
        raise GenerationError(f"template {name} failed to render: {exc}") from exc


def isis_system_id(router_id: str) -> str:
    """Derive the 6-byte IS-IS system ID from an IPv4 router-id.

    Each octet is zero-padded to three digits and the twelve digits are regrouped, so
    ``10.0.0.11`` becomes ``0100.0000.0011``. The mapping is injective, which guarantees
    unique system IDs for unique router-ids.
    """
    octets = ipaddress.IPv4Address(router_id).packed
    digits = "".join(f"{octet:03d}" for octet in octets)
    return f"{digits[0:4]}.{digits[4:8]}.{digits[8:12]}"


def isis_net(router_id: str, area: str) -> str:
    """IS-IS NET: ``<area>.<system-id>.00``."""
    return f"{area}.{isis_system_id(router_id)}.00"


def policies_for_headend(policies: Sequence[SrPolicy], headend: str) -> list[SrPolicy]:
    """Policies instantiated on ``headend``, in deterministic order."""
    return sorted((p for p in policies if p.headend == headend), key=lambda p: p.name)


def policy_context(topo: Topology, policy: SrPolicy) -> dict[str, Any]:
    """Template context describing one policy and its candidate paths."""
    candidates = []
    for candidate in policy.candidates:
        hops = []
        for position, segment in enumerate(candidate.segments, start=1):
            if isinstance(segment, NodeSegment):
                comment = f"node SID of {segment.node}"
            else:
                comment = f"adjacency SID {segment.node}->{segment.neighbor}"
            hops.append(
                {"index": position * INDEX_STEP, "label": segment.label, "comment": comment}
            )
        comment = f"{candidate.path.describe()} ({candidate.metric} {candidate.cost})"
        if candidate.mode is EncodeMode.ECMP_SAFE:
            comment += ", ecmp-safe: traffic follows every equal-cost path"
        candidates.append(
            {
                "name": candidate.name,
                "preference": candidate.preference,
                "segment_list": f"{policy.name}-{candidate.name}",
                "hops": hops,
                "comment": comment,
            }
        )
    return {
        "name": policy.name,
        "headend": policy.headend,
        "endpoint": policy.endpoint,
        "endpoint_ip": topo.node(policy.endpoint).router_id,
        "color": policy.color,
        "bsid": policy.binding_sid,
        "bandwidth_mbps": f"{policy.bandwidth_mbps:g}",
        "candidates": candidates,
    }
