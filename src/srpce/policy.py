"""SR policies (RFC 9256): candidate paths, declarative intents and their computation.

An *intent* states what a policy must achieve (head-end, end-point, color, constraints,
optional diversity, bandwidth). :func:`compute_policies` turns intents into
:class:`SrPolicy` objects whose candidate paths carry verified segment lists, reserving
bandwidth along the way so that later intents see what earlier ones consumed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path as FilePath
from typing import Final

import yaml

from .cspf import Constraints, compute_path, make_edge_filter
from .disjoint import DISJOINT_MODES, compute_disjoint_pair
from .errors import ConstraintError
from .model import Path, Topology
from .segments import EncodeMode, SidList, encode_path, segment_labels, verify_encoding
from .spf import FibCache
from .topology import NAME_RE, is_int

PREF_PRIMARY: Final = 200
PREF_BACKUP: Final = 100
PREF_FALLBACK: Final = 50
DEFAULT_BSID_BASE: Final = 30000

_INTENT_KEYS = frozenset(
    {
        "name",
        "headend",
        "endpoint",
        "color",
        "bandwidth_mbps",
        "constraints",
        "disjoint",
        "fallback_igp",
        "encode",
        "binding_sid",
    }
)


@dataclass(frozen=True)
class CandidatePath:
    """One candidate path of an SR policy."""

    name: str
    preference: int
    kind: str
    path: Path
    segments: SidList
    metric: str
    mode: EncodeMode

    @property
    def cost(self) -> int:
        return self.path.cost(self.metric)

    @property
    def labels(self) -> list[int]:
        return segment_labels(self.segments)


@dataclass(frozen=True)
class SrPolicy:
    """An SR policy: (head-end, color, end-point) plus ordered candidate paths."""

    name: str
    headend: str
    endpoint: str
    color: int
    binding_sid: int
    bandwidth_mbps: float
    candidates: tuple[CandidatePath, ...]

    @property
    def primary(self) -> CandidatePath:
        return self.candidates[0]

    @property
    def max_depth(self) -> int:
        return max(len(c.segments) for c in self.candidates)


@dataclass(frozen=True)
class PolicyIntent:
    """Declarative request for one SR policy."""

    name: str
    headend: str
    endpoint: str
    color: int
    bandwidth_mbps: float = 0.0
    constraints: Constraints = field(default_factory=Constraints)
    disjoint: str = "none"
    fallback_igp: bool = False
    encode: EncodeMode = EncodeMode.EXACT
    binding_sid: int | None = None


def load_intents(path: str | FilePath) -> list[PolicyIntent]:
    """Read policy intents from a YAML/JSON file."""
    file = FilePath(path)
    try:
        text = file.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConstraintError(f"cannot read intents file {file}: {exc}") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConstraintError(f"{file}: invalid YAML: {exc}") from exc
    return intents_from_data(data, source=str(file))


def intents_from_data(data: object, source: str = "<intents>") -> list[PolicyIntent]:
    """Validate a parsed intents document (``{"policies": [...]}``)."""
    if isinstance(data, Mapping):
        unknown = sorted(set(data) - {"policies"})
        if unknown:
            raise ConstraintError(f"{source}: unknown top-level key(s): {', '.join(unknown)}")
        items = data.get("policies")
    else:
        items = data
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)) or not items:
        raise ConstraintError(f"{source}: 'policies' must be a non-empty list")
    return [_parse_intent(item, f"{source}: policies[{i}]") for i, item in enumerate(items)]


def _parse_intent(item: object, where: str) -> PolicyIntent:
    if not isinstance(item, Mapping):
        raise ConstraintError(f"{where} must be a mapping")
    unknown = sorted(set(item) - _INTENT_KEYS, key=str)
    if unknown:
        raise ConstraintError(f"{where}: unknown key(s) {', '.join(map(str, unknown))}")
    for key in ("name", "headend", "endpoint", "color"):
        if key not in item:
            raise ConstraintError(f"{where}: missing required key {key!r}")
    name = item["name"]
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise ConstraintError(f"{where}: name {name!r} must match {NAME_RE.pattern}")
    where = f"policy {name!r}"
    for key in ("headend", "endpoint"):
        if not isinstance(item[key], str):
            raise ConstraintError(f"{where}: {key} must be a node name")
    color = item["color"]
    if not is_int(color) or not 1 <= int(color) <= 4_294_967_295:
        raise ConstraintError(f"{where}: color must be an integer in 1..4294967295")

    raw_constraints = item.get("constraints") or {}
    if not isinstance(raw_constraints, Mapping):
        raise ConstraintError(f"{where}: constraints must be a mapping")
    constraints = Constraints.from_mapping(raw_constraints)

    bandwidth = item.get("bandwidth_mbps")
    if bandwidth is not None and "bandwidth_mbps" in raw_constraints:
        raise ConstraintError(f"{where}: specify bandwidth_mbps once (top level or constraints)")
    if bandwidth is None:
        bandwidth = constraints.bandwidth_mbps
    if isinstance(bandwidth, bool) or not isinstance(bandwidth, (int, float)) or bandwidth < 0:
        raise ConstraintError(f"{where}: bandwidth_mbps must be a number >= 0")
    constraints = constraints.with_bandwidth(float(bandwidth))

    disjoint = item.get("disjoint", "none")
    if disjoint is None or disjoint is False:
        disjoint = "none"
    if disjoint != "none" and disjoint not in DISJOINT_MODES:
        raise ConstraintError(f"{where}: disjoint must be one of none, {', '.join(DISJOINT_MODES)}")
    fallback = item.get("fallback_igp", False)
    if not isinstance(fallback, bool):
        raise ConstraintError(f"{where}: fallback_igp must be true or false")
    try:
        mode = EncodeMode(str(item.get("encode", "exact")))
    except ValueError:
        raise ConstraintError(
            f"{where}: encode must be one of {', '.join(m.value for m in EncodeMode)}"
        ) from None
    bsid = item.get("binding_sid")
    if bsid is not None and (not is_int(bsid) or not 16 <= int(bsid) <= 1_048_575):
        raise ConstraintError(f"{where}: binding_sid must be an integer in 16..1048575")
    return PolicyIntent(
        name=name,
        headend=str(item["headend"]),
        endpoint=str(item["endpoint"]),
        color=int(color),
        bandwidth_mbps=float(bandwidth),
        constraints=constraints,
        disjoint=str(disjoint),
        fallback_igp=fallback,
        encode=mode,
        binding_sid=int(bsid) if bsid is not None else None,
    )


def _candidate(
    topo: Topology,
    fib: FibCache,
    constraints: Constraints,
    available: Mapping[str, float],
    *,
    name: str,
    preference: int,
    kind: str,
    path: Path,
    mode: EncodeMode,
) -> CandidatePath:
    edge_ok = make_edge_filter(constraints, available)
    segments = encode_path(
        topo,
        path.edges,
        mode=mode,
        edge_ok=edge_ok if mode is EncodeMode.ECMP_SAFE else None,
        fib=fib,
    )
    verify_encoding(topo, path, segments, mode=mode, edge_ok=edge_ok, fib=fib)
    return CandidatePath(
        name=name,
        preference=preference,
        kind=kind,
        path=path,
        segments=segments,
        metric=constraints.metric,
        mode=mode,
    )


def policy_from_paths(
    topo: Topology,
    fib: FibCache,
    *,
    name: str,
    headend: str,
    endpoint: str,
    color: int,
    binding_sid: int,
    bandwidth_mbps: float,
    constraints: Constraints,
    available: Mapping[str, float],
    paths: Sequence[tuple[str, int, Path]],
    mode: EncodeMode = EncodeMode.EXACT,
    fallback_igp: bool = False,
) -> SrPolicy:
    """Assemble an :class:`SrPolicy` from already-chosen paths.

    ``paths`` holds ``(candidate name, preference, path)`` tuples. Every segment list is
    produced by the encoder and then proven by forwarding simulation.
    """
    candidates = [
        _candidate(
            topo,
            fib,
            constraints,
            available,
            name=candidate_name,
            preference=preference,
            kind=candidate_name,
            path=path,
            mode=mode,
        )
        for candidate_name, preference, path in paths
    ]
    if fallback_igp:
        plain = Constraints()
        candidates.append(
            _candidate(
                topo,
                fib,
                plain,
                available,
                name="igp-fallback",
                preference=PREF_FALLBACK,
                kind="igp-fallback",
                path=compute_path(topo, headend, endpoint, plain),
                mode=EncodeMode.ECMP_SAFE,
            )
        )
    return SrPolicy(
        name=name,
        headend=headend,
        endpoint=endpoint,
        color=color,
        binding_sid=binding_sid,
        bandwidth_mbps=bandwidth_mbps,
        candidates=tuple(candidates),
    )


def compute_policy(
    topo: Topology,
    intent: PolicyIntent,
    *,
    fib: FibCache | None = None,
    available_bw: Mapping[str, float] | None = None,
    binding_sid: int,
) -> SrPolicy:
    """Compute one policy (all candidate paths) from its intent."""
    cache = fib if fib is not None else FibCache(topo)
    available: Mapping[str, float] = (
        available_bw
        if available_bw is not None
        else {edge.id: float(edge.bandwidth_mbps) for edge in topo.edges.values()}
    )
    c = intent.constraints
    if intent.encode is EncodeMode.ECMP_SAFE and (
        c.metric != "igp" or c.has_path_level_limits or c.via
    ):
        raise ConstraintError(
            f"policy {intent.name!r}: encode=ecmp-safe requires metric=igp and no "
            "via/max_hops/max_delay_us/max_cost (ECMP branches may differ in those)"
        )
    if intent.disjoint != "none":
        pair = compute_disjoint_pair(
            topo,
            intent.headend,
            intent.endpoint,
            intent.disjoint,
            c,
            available_bw=available,
        )
        chosen = [("primary", PREF_PRIMARY, pair.primary), ("backup", PREF_BACKUP, pair.secondary)]
    else:
        primary = compute_path(topo, intent.headend, intent.endpoint, c, available_bw=available)
        chosen = [("primary", PREF_PRIMARY, primary)]
    return policy_from_paths(
        topo,
        cache,
        name=intent.name,
        headend=intent.headend,
        endpoint=intent.endpoint,
        color=intent.color,
        binding_sid=binding_sid,
        bandwidth_mbps=intent.bandwidth_mbps,
        constraints=c,
        available=available,
        paths=chosen,
        mode=intent.encode,
        fallback_igp=intent.fallback_igp,
    )


def compute_policies(
    topo: Topology,
    intents: Sequence[PolicyIntent],
    *,
    fib: FibCache | None = None,
    bsid_base: int = DEFAULT_BSID_BASE,
) -> list[SrPolicy]:
    """Compute every intent in order, reserving bandwidth on each primary path.

    Intents are processed sequentially: a policy asking for bandwidth sees the capacity
    left over by the policies before it, which makes the outcome order-dependent in the
    same way a real PCE's first-come-first-served admission is.
    """
    names = [intent.name for intent in intents]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise ConstraintError(f"duplicate policy name(s): {', '.join(duplicates)}")
    keys = [(i.headend, i.endpoint, i.color) for i in intents]
    if len(set(keys)) != len(keys):
        raise ConstraintError("two policies share the same (headend, endpoint, color)")
    explicit = [i.binding_sid for i in intents if i.binding_sid is not None]
    if len(set(explicit)) != len(explicit):
        raise ConstraintError("two policies share the same explicit binding SID")

    cache = fib if fib is not None else FibCache(topo)
    available = {edge.id: float(edge.bandwidth_mbps) for edge in topo.edges.values()}
    used_bsids = set(explicit)
    next_bsid = bsid_base
    policies: list[SrPolicy] = []
    for intent in intents:
        if intent.binding_sid is not None:
            bsid = intent.binding_sid
        else:
            while next_bsid in used_bsids:
                next_bsid += 1
            bsid = next_bsid
            used_bsids.add(bsid)
        policy = compute_policy(topo, intent, fib=cache, available_bw=available, binding_sid=bsid)
        if intent.bandwidth_mbps > 0:
            for edge in policy.primary.path.edges:
                available[edge.id] = available.get(edge.id, 0.0) - intent.bandwidth_mbps
        policies.append(policy)
    return policies
