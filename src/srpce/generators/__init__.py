"""Device configuration generators (FRRouting and Cisco IOS-XR)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Final

from ..errors import GenerationError
from ..model import Topology
from ..policy import SrPolicy
from . import frr, iosxr

POLICY_TARGETS: Final = ("frr", "iosxr")


def render_policy_configs(
    topo: Topology, policies: Sequence[SrPolicy], target: str
) -> dict[str, str]:
    """Render one policy configuration file per head-end: ``{filename: content}``."""
    headends = sorted({policy.headend for policy in policies})
    if target == "frr":
        return {f"{name}.frr.conf": frr.render_policies(topo, policies, name) for name in headends}
    if target == "iosxr":
        return {
            f"{name}.iosxr.cfg": iosxr.render_policies(topo, policies, name) for name in headends
        }
    raise GenerationError(f"unknown target {target!r}; use one of {', '.join(POLICY_TARGETS)}")


def write_files(files: dict[str, str], out_dir: str | Path) -> list[Path]:
    """Write ``{filename: content}`` below ``out_dir`` and return the created paths."""
    root = Path(out_dir)
    root.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name, text in sorted(files.items()):
        target = root / name
        target.write_text(text, encoding="utf-8")
        written.append(target)
    return written
