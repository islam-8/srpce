"""Cisco IOS-XR generator: SR-TE policies with explicit segment lists.

Only the SR-TE policy configuration is generated (the IGP/SR underlay of a production
IOS-XR network is operator-specific). The output follows the documented
``segment-routing traffic-eng`` syntax but, unlike the FRR output, it is *not* validated
against a live IOS-XR device in this repository's test-suite; review it before use.
"""

from __future__ import annotations

from collections.abc import Sequence

from ..model import Topology
from ..policy import SrPolicy
from .common import policies_for_headend, policy_context, render_template


def render_policies(topo: Topology, policies: Sequence[SrPolicy], headend: str) -> str:
    """The ``segment-routing traffic-eng`` configuration for policies hosted on ``headend``."""
    topo.node(headend)
    hosted = policies_for_headend(policies, headend)
    return render_template(
        "iosxr_policies.cfg.j2",
        {"headend": headend, "policies": [policy_context(topo, policy) for policy in hosted]},
    )
