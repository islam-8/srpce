"""Topology loader and validator: YAML/JSON document -> :class:`~srpce.model.Topology`.

All problems found in a document are collected and reported together, so a user can fix
a broken file in one pass instead of one error at a time.
"""

from __future__ import annotations

import ipaddress
import re
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .errors import TopologyError
from .model import Edge, Link, Node, Topology

NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
LINK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.#-]{0,63}$")
IFACE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9/._:-]{0,31}$")

MAX_ISIS_METRIC = 16_777_214
MAX_DELAY_US = 16_777_215
MAX_MPLS_LABEL = 1_048_575
MIN_UNRESERVED_LABEL = 16
MAX_SRLG = 4_294_967_295
DEFAULT_SRGB_START = 16000
DEFAULT_SRGB_END = 23999
DEFAULT_ADJ_SID_BASE = 24000
ROLES = ("P", "PE", "RR", "ABR", "ASBR")

_TOP_KEYS = frozenset({"name", "srgb", "adj_sid_base", "nodes", "links"})
_NODE_KEYS = frozenset({"name", "router_id", "sid_index", "role", "msd", "site"})
_LINK_KEYS = frozenset(
    {
        "id",
        "a",
        "b",
        "subnet",
        "igp_metric",
        "te_metric",
        "delay_us",
        "bandwidth_mbps",
        "affinity",
        "srlg",
        "adj_sid",
    }
)
_ENDPOINT_KEYS = frozenset({"node", "interface"})


def ip_only(address: str) -> str:
    """Strip the prefix length from an ``a.b.c.d/len`` interface address."""
    return address.split("/", 1)[0]


def is_int(value: object) -> bool:
    """True for real integers (``bool`` is deliberately excluded)."""
    return isinstance(value, int) and not isinstance(value, bool)


class _Problems:
    """Accumulates human-readable validation problems."""

    def __init__(self) -> None:
        self.items: list[str] = []

    def add(self, where: str, message: str) -> None:
        self.items.append(f"{where}: {message}")

    def unknown_keys(self, where: str, mapping: Mapping[str, Any], allowed: frozenset[str]) -> None:
        for key in sorted(set(mapping) - allowed, key=str):
            self.add(where, f"unknown key {key!r} (allowed: {', '.join(sorted(allowed))})")

    def _read_int(
        self,
        where: str,
        mapping: Mapping[str, Any],
        key: str,
        minimum: int | None,
        maximum: int | None,
    ) -> int | None:
        value = mapping[key]
        if not is_int(value):
            self.add(where, f"{key} must be an integer, got {value!r}")
            return None
        number = int(value)
        if minimum is not None and number < minimum:
            self.add(where, f"{key} must be >= {minimum}, got {number}")
        if maximum is not None and number > maximum:
            self.add(where, f"{key} must be <= {maximum}, got {number}")
        return number

    def required_int(
        self,
        where: str,
        mapping: Mapping[str, Any],
        key: str,
        *,
        minimum: int | None = None,
        maximum: int | None = None,
    ) -> int | None:
        """Read a mandatory integer; ``None`` (plus a recorded problem) if missing or invalid."""
        if key not in mapping:
            self.add(where, f"missing required key {key!r}")
            return None
        return self._read_int(where, mapping, key, minimum, maximum)

    def optional_int(
        self,
        where: str,
        mapping: Mapping[str, Any],
        key: str,
        default: int,
        *,
        minimum: int | None = None,
        maximum: int | None = None,
    ) -> int:
        """Read an optional integer, falling back to ``default`` when absent or invalid."""
        if key not in mapping:
            return default
        value = self._read_int(where, mapping, key, minimum, maximum)
        return default if value is None else value


@dataclass(frozen=True)
class _LinkSpec:
    where: str
    link_id: str
    a_node: str
    a_if: str
    b_node: str
    b_if: str
    subnet: ipaddress.IPv4Network
    a_ip: str
    b_ip: str
    igp: int
    te: int
    delay: int
    bandwidth: int
    affinity: frozenset[str]
    srlgs: frozenset[int]
    adj_a: int | None
    adj_b: int | None


def load_topology(path: str | Path) -> Topology:
    """Read a YAML (or JSON) topology file and return a validated :class:`Topology`."""
    file = Path(path)
    try:
        text = file.read_text(encoding="utf-8")
    except OSError as exc:
        raise TopologyError(f"cannot read topology file {file}: {exc}") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise TopologyError(f"{file}: invalid YAML: {exc}") from exc
    return topology_from_dict(data, source=str(file))


def topology_from_dict(data: object, source: str = "<dict>") -> Topology:
    """Validate a parsed topology document and build the :class:`Topology`."""
    if not isinstance(data, Mapping):
        raise TopologyError(f"{source}: the top-level document must be a mapping")
    problems = _Problems()
    problems.unknown_keys("topology", data, _TOP_KEYS)

    name = data.get("name", "topology")
    if not isinstance(name, str) or not name.strip():
        problems.add("topology", "name must be a non-empty string")
        name = "topology"

    srgb_start, srgb_end = _parse_srgb(problems, data.get("srgb"))
    adj_base = problems.optional_int(
        "topology",
        data,
        "adj_sid_base",
        DEFAULT_ADJ_SID_BASE,
        minimum=MIN_UNRESERVED_LABEL,
        maximum=MAX_MPLS_LABEL,
    )

    nodes = _parse_nodes(problems, data.get("nodes"), srgb_start, srgb_end)
    specs = _parse_links(problems, data.get("links"), nodes)
    links = _build_links(problems, specs, nodes, srgb_start, srgb_end, adj_base)
    _check_addresses(problems, nodes, specs)
    if not problems.items:
        _check_connected(problems, nodes, specs)

    if problems.items:
        listing = "\n".join(f"  - {item}" for item in problems.items)
        raise TopologyError(f"{len(problems.items)} problem(s) found in {source}:\n{listing}")
    return Topology(name, srgb_start, srgb_end, nodes.values(), links)


# --------------------------------------------------------------------------- parts
def _parse_srgb(problems: _Problems, raw: object) -> tuple[int, int]:
    if raw is None:
        return DEFAULT_SRGB_START, DEFAULT_SRGB_END
    if not isinstance(raw, Mapping):
        problems.add("srgb", "must be a mapping with 'start' and 'end'")
        return DEFAULT_SRGB_START, DEFAULT_SRGB_END
    problems.unknown_keys("srgb", raw, frozenset({"start", "end"}))
    start = problems.required_int(
        "srgb", raw, "start", minimum=MIN_UNRESERVED_LABEL, maximum=MAX_MPLS_LABEL
    )
    end = problems.required_int(
        "srgb", raw, "end", minimum=MIN_UNRESERVED_LABEL, maximum=MAX_MPLS_LABEL
    )
    if start is None or end is None:
        return DEFAULT_SRGB_START, DEFAULT_SRGB_END
    if end <= start:
        problems.add("srgb", f"end ({end}) must be greater than start ({start})")
    return start, end


def _parse_nodes(
    problems: _Problems, raw: object, srgb_start: int, srgb_end: int
) -> dict[str, Node]:
    nodes: dict[str, Node] = {}
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)) or not raw:
        problems.add("nodes", "must be a non-empty list")
        return nodes
    srgb_size = srgb_end - srgb_start + 1
    seen_ids: dict[str, str] = {}
    seen_sid: dict[int, str] = {}
    for position, item in enumerate(raw):
        where = f"nodes[{position}]"
        if not isinstance(item, Mapping):
            problems.add(where, "must be a mapping")
            continue
        problems.unknown_keys(where, item, _NODE_KEYS)
        node_name = item.get("name")
        if not isinstance(node_name, str) or not NAME_RE.match(node_name):
            problems.add(where, f"name {node_name!r} must match {NAME_RE.pattern}")
            continue
        where = f"node {node_name!r}"
        if node_name in nodes:
            problems.add(where, "duplicate node name")
            continue
        router_id = item.get("router_id")
        try:
            rid = ipaddress.IPv4Address(str(router_id))
            router_id = str(rid)
        except ValueError:
            problems.add(where, f"router_id {router_id!r} is not a valid IPv4 address")
            router_id = "0.0.0.0"
        else:
            if router_id in seen_ids:
                problems.add(where, f"router_id {router_id} already used by {seen_ids[router_id]}")
            seen_ids[router_id] = node_name
        sid_index = problems.required_int(
            where, item, "sid_index", minimum=0, maximum=srgb_size - 1
        )
        if sid_index is not None:
            if sid_index in seen_sid:
                problems.add(where, f"sid_index {sid_index} already used by {seen_sid[sid_index]}")
            seen_sid[sid_index] = node_name
        role = item.get("role", "P")
        if role not in ROLES:
            problems.add(where, f"role {role!r} must be one of {', '.join(ROLES)}")
            role = "P"
        msd = problems.optional_int(where, item, "msd", 8, minimum=1, maximum=255)
        site = item.get("site", "")
        if not isinstance(site, str):
            problems.add(where, "site must be a string")
            site = ""
        nodes[node_name] = Node(
            name=node_name,
            router_id=str(router_id),
            sid_index=sid_index if sid_index is not None else 0,
            role=str(role),
            msd=msd,
            site=site,
        )
    return nodes


def _parse_endpoint(
    problems: _Problems, where: str, raw: object, nodes: Mapping[str, Node]
) -> tuple[str, str] | None:
    if not isinstance(raw, Mapping):
        problems.add(where, "must be a mapping with 'node' and 'interface'")
        return None
    problems.unknown_keys(where, raw, _ENDPOINT_KEYS)
    node = raw.get("node")
    interface = raw.get("interface")
    ok = True
    if not isinstance(node, str) or node not in nodes:
        problems.add(where, f"node {node!r} is not defined in 'nodes'")
        ok = False
    if not isinstance(interface, str) or not IFACE_RE.match(interface):
        problems.add(where, f"interface {interface!r} must match {IFACE_RE.pattern}")
        ok = False
    if not ok:
        return None
    return str(node), str(interface)


def _parse_links(problems: _Problems, raw: object, nodes: Mapping[str, Node]) -> list[_LinkSpec]:
    specs: list[_LinkSpec] = []
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)) or not raw:
        problems.add("links", "must be a non-empty list")
        return specs
    used_ids: set[str] = set()
    used_ifaces: set[tuple[str, str]] = set()
    auto_counter: dict[str, int] = {}
    for position, item in enumerate(raw):
        where = f"links[{position}]"
        if not isinstance(item, Mapping):
            problems.add(where, "must be a mapping")
            continue
        problems.unknown_keys(where, item, _LINK_KEYS)
        a = _parse_endpoint(problems, f"{where}.a", item.get("a"), nodes)
        b = _parse_endpoint(problems, f"{where}.b", item.get("b"), nodes)
        if a is None or b is None:
            continue
        if a[0] == b[0]:
            problems.add(where, f"link connects node {a[0]!r} to itself")
            continue

        explicit_id = item.get("id")
        if explicit_id is None:
            base = f"{a[0]}-{b[0]}"
            auto_counter[base] = auto_counter.get(base, 0) + 1
            link_id = base if auto_counter[base] == 1 else f"{base}-{auto_counter[base]}"
        elif isinstance(explicit_id, str) and LINK_ID_RE.match(explicit_id):
            link_id = explicit_id
        else:
            problems.add(where, f"id {explicit_id!r} must match {LINK_ID_RE.pattern}")
            continue
        where = f"link {link_id!r}"
        if link_id in used_ids:
            problems.add(where, "duplicate link id")
            continue
        used_ids.add(link_id)

        for endpoint in (a, b):
            if endpoint in used_ifaces:
                problems.add(where, f"interface {endpoint[1]} on {endpoint[0]} is used twice")
            used_ifaces.add(endpoint)

        parsed = _parse_subnet(problems, where, item.get("subnet"))
        igp = problems.required_int(where, item, "igp_metric", minimum=1, maximum=MAX_ISIS_METRIC)
        if "te_metric" in item:
            te = problems.required_int(where, item, "te_metric", minimum=1, maximum=MAX_ISIS_METRIC)
        else:
            te = igp
        delay = problems.optional_int(where, item, "delay_us", 1, minimum=1, maximum=MAX_DELAY_US)
        bandwidth = problems.required_int(where, item, "bandwidth_mbps", minimum=1)
        affinity = _parse_affinity(problems, where, item.get("affinity", []))
        srlgs = _parse_srlgs(problems, where, item.get("srlg", []))
        adj_a, adj_b = _parse_adj_sids(problems, where, item.get("adj_sid"))

        if parsed is None or igp is None or bandwidth is None or te is None:
            continue
        network, a_ip, b_ip = parsed
        specs.append(
            _LinkSpec(
                where=where,
                link_id=link_id,
                a_node=a[0],
                a_if=a[1],
                b_node=b[0],
                b_if=b[1],
                subnet=network,
                a_ip=a_ip,
                b_ip=b_ip,
                igp=igp,
                te=te,
                delay=delay,
                bandwidth=bandwidth,
                affinity=affinity,
                srlgs=srlgs,
                adj_a=adj_a,
                adj_b=adj_b,
            )
        )
    return specs


def _parse_subnet(
    problems: _Problems, where: str, raw: object
) -> tuple[ipaddress.IPv4Network, str, str] | None:
    try:
        network = ipaddress.IPv4Network(str(raw), strict=True)
    except ValueError:
        problems.add(where, f"subnet {raw!r} is not a valid IPv4 network (e.g. 10.10.1.0/31)")
        return None
    if network.prefixlen not in (30, 31):
        problems.add(where, f"subnet {network} must be a /30 or /31 point-to-point network")
        return None
    hosts = list(network.hosts())
    return network, f"{hosts[0]}/{network.prefixlen}", f"{hosts[1]}/{network.prefixlen}"


def _parse_affinity(problems: _Problems, where: str, raw: object) -> frozenset[str]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        problems.add(where, "affinity must be a list of names")
        return frozenset()
    names: set[str] = set()
    for tag in raw:
        if isinstance(tag, str) and NAME_RE.match(tag):
            names.add(tag)
        else:
            problems.add(where, f"affinity name {tag!r} must match {NAME_RE.pattern}")
    return frozenset(names)


def _parse_srlgs(problems: _Problems, where: str, raw: object) -> frozenset[int]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        problems.add(where, "srlg must be a list of integers")
        return frozenset()
    groups: set[int] = set()
    for value in raw:
        if is_int(value) and 1 <= int(value) <= MAX_SRLG:
            groups.add(int(value))
        else:
            problems.add(where, f"srlg value {value!r} must be an integer in 1..{MAX_SRLG}")
    return frozenset(groups)


def _parse_adj_sids(problems: _Problems, where: str, raw: object) -> tuple[int | None, int | None]:
    if raw is None:
        return None, None
    if not isinstance(raw, Mapping):
        problems.add(where, "adj_sid must be a mapping with optional keys 'a' and 'b'")
        return None, None
    problems.unknown_keys(f"{where}.adj_sid", raw, frozenset({"a", "b"}))
    values: list[int | None] = []
    for side in ("a", "b"):
        value = raw.get(side)
        if value is None:
            values.append(None)
        elif is_int(value) and MIN_UNRESERVED_LABEL <= int(value) <= MAX_MPLS_LABEL:
            values.append(int(value))
        else:
            problems.add(
                where,
                f"adj_sid.{side} {value!r} must be an integer in "
                f"{MIN_UNRESERVED_LABEL}..{MAX_MPLS_LABEL}",
            )
            values.append(None)
    return values[0], values[1]


def _build_links(
    problems: _Problems,
    specs: Sequence[_LinkSpec],
    nodes: Mapping[str, Node],
    srgb_start: int,
    srgb_end: int,
    adj_base: int,
) -> list[Link]:
    """Allocate adjacency SIDs and expand every spec into a bidirectional :class:`Link`."""
    used: dict[str, set[int]] = {name: set() for name in nodes}

    def in_srgb(label: int) -> bool:
        return srgb_start <= label <= srgb_end

    # Explicit labels first, so automatic allocation can never collide with them.
    for spec in sorted(specs, key=lambda s: s.link_id):
        for node, label in ((spec.a_node, spec.adj_a), (spec.b_node, spec.adj_b)):
            if label is None:
                continue
            if in_srgb(label):
                problems.add(spec.where, f"adj_sid {label} lies inside the SRGB")
            if label in used[node]:
                problems.add(spec.where, f"adj_sid {label} is used twice on node {node}")
            used[node].add(label)

    next_label = dict.fromkeys(nodes, adj_base)

    def allocate(node: str) -> int:
        label = next_label[node]
        while label in used[node] or in_srgb(label):
            label += 1
        if label > MAX_MPLS_LABEL:
            problems.add(f"node {node!r}", "adjacency SID label space exhausted")
            label = MAX_MPLS_LABEL
        used[node].add(label)
        next_label[node] = label + 1
        return label

    links: list[Link] = []
    for spec in sorted(specs, key=lambda s: s.link_id):
        adj_a = spec.adj_a if spec.adj_a is not None else allocate(spec.a_node)
        adj_b = spec.adj_b if spec.adj_b is not None else allocate(spec.b_node)
        common: dict[str, Any] = {
            "link_id": spec.link_id,
            "igp_metric": spec.igp,
            "te_metric": spec.te,
            "delay_us": spec.delay,
            "bandwidth_mbps": spec.bandwidth,
            "affinity": spec.affinity,
            "srlgs": spec.srlgs,
        }
        forward = Edge(
            id=f"{spec.a_node}:{spec.a_if}",
            src=spec.a_node,
            dst=spec.b_node,
            src_if=spec.a_if,
            dst_if=spec.b_if,
            src_ip=spec.a_ip,
            dst_ip=spec.b_ip,
            adj_sid=adj_a,
            **common,
        )
        reverse = Edge(
            id=f"{spec.b_node}:{spec.b_if}",
            src=spec.b_node,
            dst=spec.a_node,
            src_if=spec.b_if,
            dst_if=spec.a_if,
            src_ip=spec.b_ip,
            dst_ip=spec.a_ip,
            adj_sid=adj_b,
            **common,
        )
        links.append(
            Link(
                id=spec.link_id,
                a=spec.a_node,
                b=spec.b_node,
                subnet=str(spec.subnet),
                forward=forward,
                reverse=reverse,
            )
        )
    return links


def _check_addresses(
    problems: _Problems, nodes: Mapping[str, Node], specs: Sequence[_LinkSpec]
) -> None:
    owners: dict[str, str] = {}
    for router in nodes.values():
        owners[router.router_id] = f"router-id of {router.name}"
    seen: list[tuple[ipaddress.IPv4Network, str]] = []
    for spec in specs:
        for node, address in ((spec.a_node, spec.a_ip), (spec.b_node, spec.b_ip)):
            plain = ip_only(address)
            owner = f"{node}:{spec.a_if if node == spec.a_node else spec.b_if}"
            if plain in owners:
                problems.add(spec.where, f"address {plain} already used by {owners[plain]}")
            owners[plain] = owner
        for other, other_where in seen:
            if spec.subnet.overlaps(other):
                problems.add(spec.where, f"subnet {spec.subnet} overlaps {other} ({other_where})")
        seen.append((spec.subnet, spec.where))


def _check_connected(
    problems: _Problems, nodes: Mapping[str, Node], specs: Sequence[_LinkSpec]
) -> None:
    adjacency: dict[str, set[str]] = {name: set() for name in nodes}
    for spec in specs:
        adjacency[spec.a_node].add(spec.b_node)
        adjacency[spec.b_node].add(spec.a_node)
    start = next(iter(nodes))
    reached = {start}
    queue: deque[str] = deque([start])
    while queue:
        current = queue.popleft()
        for neighbour in adjacency[current]:
            if neighbour not in reached:
                reached.add(neighbour)
                queue.append(neighbour)
    missing = sorted(set(nodes) - reached)
    if missing:
        problems.add(
            "topology",
            f"graph is not connected; unreachable from {start!r}: {', '.join(missing)}",
        )
