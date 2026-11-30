"""Application services shared by the command-line interface and the REST API.

Each ``solve_*`` function runs a complete use case (compute, encode, self-verify) and
returns a result object with a ``to_dict`` method producing JSON-ready data. Keeping this
logic in one place guarantees that the CLI and the API can never disagree.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .cspf import DEFAULT_K_LIMIT, Constraints, compute_path, make_edge_filter
from .disjoint import DisjointPair, compute_disjoint_pair
from .errors import ConstraintError
from .model import Path, Topology
from .render import constraints_dict, path_dict, sid_list_dict
from .segments import (
    EncodeMode,
    SidList,
    encode_path,
    segment_labels,
    simulate_forwarding,
    verify_encoding,
)
from .spf import FibCache


def encode_mode_for(constraints: Constraints, ecmp: bool) -> EncodeMode:
    """Select the encoding mode, rejecting combinations ECMP-safe encoding cannot honour."""
    if not ecmp:
        return EncodeMode.EXACT
    if constraints.metric != "igp" or constraints.has_path_level_limits or constraints.via:
        raise ConstraintError(
            "ECMP-safe encoding requires metric igp and no via/max-hops/max-delay/max-cost limits"
        )
    return EncodeMode.ECMP_SAFE


def encode_verified(
    topo: Topology,
    fib: FibCache,
    path: Path,
    constraints: Constraints,
    mode: EncodeMode,
) -> SidList:
    """Encode ``path`` and prove the segment list correct by forwarding simulation."""
    edge_ok = make_edge_filter(constraints)
    segments = encode_path(
        topo,
        path.edges,
        mode=mode,
        edge_ok=edge_ok if mode is EncodeMode.ECMP_SAFE else None,
        fib=fib,
    )
    verify_encoding(topo, path, segments, mode=mode, edge_ok=edge_ok, fib=fib)
    return segments


@dataclass(frozen=True)
class PathResult:
    """A computed constrained path with its verified segment list."""

    src: str
    dst: str
    constraints: Constraints
    mode: EncodeMode
    path: Path
    segments: SidList
    forwarding_paths: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "src": self.src,
            "dst": self.dst,
            "constraints": constraints_dict(self.constraints),
            "encode_mode": self.mode.value,
            "path": path_dict(self.path, self.constraints.metric),
            "segments": sid_list_dict(self.segments),
            "labels": segment_labels(self.segments),
            "forwarding_paths": self.forwarding_paths,
        }


def solve_path(
    topo: Topology,
    fib: FibCache,
    src: str,
    dst: str,
    constraints: Constraints,
    *,
    ecmp: bool = False,
    k_limit: int = DEFAULT_K_LIMIT,
) -> PathResult:
    """Compute, encode and verify the best path ``src -> dst`` under ``constraints``."""
    mode = encode_mode_for(constraints, ecmp)
    path = compute_path(topo, src, dst, constraints, k_limit=k_limit)
    segments = encode_verified(topo, fib, path, constraints, mode)
    forwarding = simulate_forwarding(topo, src, segments, fib=fib)
    return PathResult(
        src=src,
        dst=dst,
        constraints=constraints,
        mode=mode,
        path=path,
        segments=segments,
        forwarding_paths=len(forwarding.paths),
    )


@dataclass(frozen=True)
class DisjointResult:
    """An optimal disjoint pair with a verified segment list for each path."""

    src: str
    dst: str
    constraints: Constraints
    mode: EncodeMode
    pair: DisjointPair
    primary_segments: SidList
    secondary_segments: SidList

    def to_dict(self) -> dict[str, Any]:
        metric = self.pair.metric
        return {
            "src": self.src,
            "dst": self.dst,
            "mode": self.pair.mode,
            "metric": metric,
            "total_cost": self.pair.total_cost,
            "optimal": self.pair.optimal,
            "candidates_examined": self.pair.candidates_examined,
            "encode_mode": self.mode.value,
            "constraints": constraints_dict(self.constraints),
            "primary": {
                "path": path_dict(self.pair.primary, metric),
                "segments": sid_list_dict(self.primary_segments),
                "labels": segment_labels(self.primary_segments),
            },
            "secondary": {
                "path": path_dict(self.pair.secondary, metric),
                "segments": sid_list_dict(self.secondary_segments),
                "labels": segment_labels(self.secondary_segments),
            },
        }


def solve_disjoint(
    topo: Topology,
    fib: FibCache,
    src: str,
    dst: str,
    disjoint_mode: str,
    constraints: Constraints,
    *,
    ecmp: bool = False,
) -> DisjointResult:
    """Compute, encode and verify the optimal disjoint path pair ``src <-> dst``."""
    mode = encode_mode_for(constraints, ecmp)
    pair = compute_disjoint_pair(topo, src, dst, disjoint_mode, constraints)
    return DisjointResult(
        src=src,
        dst=dst,
        constraints=constraints,
        mode=mode,
        pair=pair,
        primary_segments=encode_verified(topo, fib, pair.primary, constraints, mode),
        secondary_segments=encode_verified(topo, fib, pair.secondary, constraints, mode),
    )
