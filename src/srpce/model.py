"""Core data model: nodes, directed edges, links, paths, failures and the topology graph.

The engine works on a *directed multigraph*. Every physical link is declared once and
expands into two directed :class:`Edge` objects (one per direction). An edge is
identified by the pair ``(source node, egress interface)`` which is unique by
construction, e.g. ``"pe1:eth1"``. Parallel links between the same pair of nodes are
therefore first-class citizens.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from .errors import ConstraintError, TopologyError

METRIC_KINDS: tuple[str, ...] = ("igp", "te", "delay")
_METRIC_ATTR: dict[str, str] = {"igp": "igp_metric", "te": "te_metric", "delay": "delay_us"}


def metric_attr(kind: str) -> str:
    """Return the :class:`Edge` attribute that stores metric ``kind``."""
    try:
        return _METRIC_ATTR[kind]
    except KeyError:
        raise ConstraintError(
            f"unknown metric {kind!r}; expected one of {', '.join(METRIC_KINDS)}"
        ) from None


@dataclass(frozen=True, slots=True)
class Node:
    """A router in the SR domain."""

    name: str
    router_id: str
    sid_index: int
    role: str = "P"
    msd: int = 8
    site: str = ""


@dataclass(frozen=True, slots=True)
class Edge:
    """One direction of a physical link."""

    id: str
    link_id: str
    src: str
    dst: str
    src_if: str
    dst_if: str
    src_ip: str
    dst_ip: str
    igp_metric: int
    te_metric: int
    delay_us: int
    bandwidth_mbps: int
    affinity: frozenset[str]
    srlgs: frozenset[int]
    adj_sid: int

    def metric(self, kind: str) -> int:
        """Return this edge's cost under metric ``kind`` (``igp``, ``te`` or ``delay``)."""
        return int(getattr(self, metric_attr(kind)))

    def __str__(self) -> str:
        return f"{self.src}:{self.src_if}->{self.dst}"


@dataclass(frozen=True, slots=True)
class Link:
    """A bidirectional point-to-point link (two directed edges)."""

    id: str
    a: str
    b: str
    subnet: str
    forward: Edge
    reverse: Edge

    @property
    def edges(self) -> tuple[Edge, Edge]:
        return (self.forward, self.reverse)

    def edge_from(self, node: str) -> Edge:
        """Return the directed edge that leaves ``node``."""
        if node == self.a:
            return self.forward
        if node == self.b:
            return self.reverse
        raise TopologyError(f"node {node!r} is not an endpoint of link {self.id!r}")


@dataclass(frozen=True, slots=True)
class Path:
    """A loop-free sequence of directed edges."""

    edges: tuple[Edge, ...]

    @property
    def nodes(self) -> tuple[str, ...]:
        if not self.edges:
            return ()
        return (self.edges[0].src, *(edge.dst for edge in self.edges))

    @property
    def edge_ids(self) -> tuple[str, ...]:
        return tuple(edge.id for edge in self.edges)

    @property
    def link_ids(self) -> frozenset[str]:
        return frozenset(edge.link_id for edge in self.edges)

    @property
    def src(self) -> str:
        return self.edges[0].src

    @property
    def dst(self) -> str:
        return self.edges[-1].dst

    @property
    def hops(self) -> int:
        return len(self.edges)

    @property
    def delay_us(self) -> int:
        return sum(edge.delay_us for edge in self.edges)

    @property
    def srlgs(self) -> frozenset[int]:
        found: set[int] = set()
        for edge in self.edges:
            found |= edge.srlgs
        return frozenset(found)

    @property
    def bottleneck_mbps(self) -> int:
        """Smallest link capacity along the path."""
        return min(edge.bandwidth_mbps for edge in self.edges)

    def cost(self, metric: str = "igp") -> int:
        """Total path cost under ``metric``."""
        return sum(edge.metric(metric) for edge in self.edges)

    def describe(self) -> str:
        return " -> ".join(self.nodes)


@dataclass(frozen=True, slots=True)
class Failure:
    """A set of failed links and nodes (a failure scenario or a pruning set)."""

    links: frozenset[str] = frozenset()
    nodes: frozenset[str] = frozenset()
    name: str = field(default="", compare=False)

    def blocks(self, edge: Edge) -> bool:
        """True when ``edge`` cannot carry traffic under this failure."""
        return edge.link_id in self.links or edge.src in self.nodes or edge.dst in self.nodes

    @property
    def is_empty(self) -> bool:
        return not self.links and not self.nodes

    @property
    def label(self) -> str:
        if self.name:
            return self.name
        parts = [f"link:{link}" for link in sorted(self.links)]
        parts += [f"node:{node}" for node in sorted(self.nodes)]
        return "+".join(parts) if parts else "none"


class Topology:
    """An immutable, validated SR-MPLS domain."""

    def __init__(
        self,
        name: str,
        srgb_start: int,
        srgb_end: int,
        nodes: Iterable[Node],
        links: Iterable[Link],
    ) -> None:
        self.name = name
        self.srgb_start = srgb_start
        self.srgb_end = srgb_end
        self.nodes: dict[str, Node] = {n.name: n for n in sorted(nodes, key=lambda n: n.name)}
        self.links: dict[str, Link] = {lk.id: lk for lk in sorted(links, key=lambda lk: lk.id)}
        self.edges: dict[str, Edge] = {}
        out: dict[str, list[Edge]] = {name: [] for name in self.nodes}
        for link in self.links.values():
            for edge in link.edges:
                self.edges[edge.id] = edge
                out[edge.src].append(edge)
        self._out: dict[str, tuple[Edge, ...]] = {
            name: tuple(sorted(edges, key=lambda e: (e.dst, e.id))) for name, edges in out.items()
        }
        srlg_members: dict[int, set[str]] = {}
        for link in self.links.values():
            for srlg in link.forward.srlgs:
                srlg_members.setdefault(srlg, set()).add(link.id)
        self._srlg_links: dict[int, frozenset[str]] = {
            srlg: frozenset(members) for srlg, members in srlg_members.items()
        }
        self._label_to_node: dict[int, str] = {
            self.label(n.name): n.name for n in self.nodes.values()
        }

    # ------------------------------------------------------------------ lookup
    def node(self, name: str) -> Node:
        """Return node ``name`` or raise :class:`TopologyError`."""
        try:
            return self.nodes[name]
        except KeyError:
            raise TopologyError(f"unknown node {name!r}") from None

    def link(self, link_id: str) -> Link:
        try:
            return self.links[link_id]
        except KeyError:
            raise TopologyError(f"unknown link {link_id!r}") from None

    def edge(self, edge_id: str) -> Edge:
        try:
            return self.edges[edge_id]
        except KeyError:
            raise TopologyError(f"unknown edge {edge_id!r}") from None

    def out_edges(self, node: str) -> tuple[Edge, ...]:
        """Directed edges leaving ``node`` in deterministic order."""
        try:
            return self._out[node]
        except KeyError:
            raise TopologyError(f"unknown node {node!r}") from None

    def edges_between(self, src: str, dst: str) -> tuple[Edge, ...]:
        return tuple(e for e in self.out_edges(src) if e.dst == dst)

    # ----------------------------------------------------------------- SR data
    def label(self, node: str) -> int:
        """MPLS label of the node SID of ``node`` (SRGB base + SID index)."""
        return self.srgb_start + self.node(node).sid_index

    def node_for_label(self, label: int) -> str | None:
        return self._label_to_node.get(label)

    @property
    def srgb_size(self) -> int:
        return self.srgb_end - self.srgb_start + 1

    # ------------------------------------------------------------------- views
    @property
    def srlg_ids(self) -> tuple[int, ...]:
        return tuple(sorted(self._srlg_links))

    def srlg_links(self, srlg: int) -> frozenset[str]:
        """Link ids that belong to shared-risk group ``srlg``."""
        return self._srlg_links.get(srlg, frozenset())

    @property
    def affinity_names(self) -> tuple[str, ...]:
        names: set[str] = set()
        for link in self.links.values():
            names |= link.forward.affinity
        return tuple(sorted(names))

    def failure_link(self, link_id: str) -> Failure:
        """Failure scenario: one bidirectional link goes down."""
        self.link(link_id)
        return Failure(links=frozenset({link_id}), name=f"link:{link_id}")

    def failure_node(self, node: str) -> Failure:
        """Failure scenario: one router goes down."""
        self.node(node)
        return Failure(nodes=frozenset({node}), name=f"node:{node}")

    def failure_srlg(self, srlg: int) -> Failure:
        """Failure scenario: every link in shared-risk group ``srlg`` goes down."""
        members = self.srlg_links(srlg)
        if not members:
            raise TopologyError(f"unknown SRLG {srlg}")
        return Failure(links=members, name=f"srlg:{srlg}")

    def __repr__(self) -> str:
        return (
            f"Topology(name={self.name!r}, nodes={len(self.nodes)}, "
            f"links={len(self.links)}, srlgs={len(self._srlg_links)})"
        )
