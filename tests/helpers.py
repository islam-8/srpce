"""Test helpers: compact topology builders, seeded random topologies and independent oracles.

The oracles (brute-force path enumeration, networkx shortest paths) deliberately share no
code with the engine so that agreement between the two is meaningful evidence.
"""

from __future__ import annotations

import ipaddress
import random
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import networkx as nx

from srpce.model import Edge, Topology
from srpce.topology import topology_from_dict

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
LAB = ROOT / "lab"

LinkSpec = tuple[Any, ...]  # (a, b, igp_metric) or (a, b, igp_metric, {extra link attributes})


def make_document(
    links: Sequence[LinkSpec],
    *,
    nodes: Sequence[str] | None = None,
    name: str = "test",
    msd: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Build a topology *document* from ``(a, b, metric[, attrs])`` tuples.

    Interfaces, subnets, router-ids and SID indices are generated automatically.
    """
    order: list[str] = list(nodes) if nodes is not None else []
    for spec in links:
        for node in spec[:2]:
            if node not in order:
                order.append(node)
    node_docs = [
        {
            "name": node,
            "router_id": f"10.255.{index // 250}.{index % 250 + 1}",
            "sid_index": index,
            "msd": (msd or {}).get(node, 8),
        }
        for index, node in enumerate(order)
    ]
    counters = dict.fromkeys(order, 0)
    base = int(ipaddress.IPv4Address("10.200.0.0"))
    link_docs: list[dict[str, Any]] = []
    for index, spec in enumerate(links):
        a, b, metric = spec[0], spec[1], spec[2]
        extra = dict(spec[3]) if len(spec) > 3 else {}
        counters[a] += 1
        counters[b] += 1
        doc: dict[str, Any] = {
            "a": {"node": a, "interface": f"eth{counters[a]}"},
            "b": {"node": b, "interface": f"eth{counters[b]}"},
            "subnet": f"{ipaddress.IPv4Address(base + 2 * index)}/31",
            "igp_metric": metric,
            "bandwidth_mbps": 1000,
        }
        doc.update(extra)
        link_docs.append(doc)
    return {"name": name, "nodes": node_docs, "links": link_docs}


def make_topology(
    links: Sequence[LinkSpec],
    *,
    nodes: Sequence[str] | None = None,
    name: str = "test",
    msd: dict[str, int] | None = None,
) -> Topology:
    """Build a validated topology from ``(a, b, metric[, attrs])`` tuples."""
    return topology_from_dict(make_document(links, nodes=nodes, name=name, msd=msd))


def random_links(
    rng: random.Random,
    nodes: int,
    extra: int,
    *,
    parallel: bool = False,
    srlgs: int = 0,
    max_metric: int = 4,
) -> list[LinkSpec]:
    """Random connected link list (spanning tree plus ``extra`` additional links)."""
    names = [f"n{i}" for i in range(nodes)]
    attrs: list[dict[str, Any]] = []
    links: list[list[Any]] = []
    pairs: set[frozenset[str]] = set()

    def add(a: str, b: str) -> None:
        pairs.add(frozenset((a, b)))
        links.append([a, b, rng.randint(1, max_metric)])
        attrs.append(
            {
                "delay_us": rng.randint(1, 5),
                "bandwidth_mbps": rng.choice([100, 1000, 10000]),
                "te_metric": rng.randint(1, max_metric),
            }
        )

    for index in range(1, nodes):
        add(names[rng.randrange(index)], names[index])
    attempts = 0
    while extra > 0 and attempts < 500:
        attempts += 1
        a, b = rng.sample(names, 2)
        if frozenset((a, b)) in pairs and not parallel:
            continue
        add(a, b)
        extra -= 1
    for group in range(1, srlgs + 1):
        size = min(len(links), rng.randint(2, 3))
        for index in rng.sample(range(len(links)), size):
            attrs[index].setdefault("srlg", []).append(group)
    return [(a, b, metric, attr) for (a, b, metric), attr in zip(links, attrs, strict=True)]


def random_topology(
    seed: int,
    nodes: int = 6,
    extra: int = 4,
    *,
    parallel: bool = False,
    srlgs: int = 0,
    max_metric: int = 4,
) -> Topology:
    rng = random.Random(seed)
    return make_topology(
        random_links(rng, nodes, extra, parallel=parallel, srlgs=srlgs, max_metric=max_metric)
    )


def to_digraph(topo: Topology, attr: str = "igp_metric") -> nx.DiGraph:
    """networkx view of a topology *without* parallel links."""
    graph = nx.DiGraph()
    graph.add_nodes_from(topo.nodes)
    for edge in topo.edges.values():
        assert not graph.has_edge(edge.src, edge.dst), "to_digraph needs a simple graph"
        graph.add_edge(edge.src, edge.dst, weight=getattr(edge, attr))
    return graph


def all_simple_edge_paths(topo: Topology, src: str, dst: str) -> list[tuple[Edge, ...]]:
    """Every loop-free ``src -> dst`` path as an edge tuple (exhaustive DFS)."""
    results: list[tuple[Edge, ...]] = []

    def walk(node: str, visited: set[str], trail: list[Edge]) -> None:
        if node == dst:
            results.append(tuple(trail))
            return
        for edge in topo.out_edges(node):
            if edge.dst in visited:
                continue
            visited.add(edge.dst)
            trail.append(edge)
            walk(edge.dst, visited, trail)
            trail.pop()
            visited.remove(edge.dst)

    walk(src, {src}, [])
    return results


def disjoint_by_definition(a: Sequence[Edge], b: Sequence[Edge], mode: str) -> bool:
    """Independent statement of link/node/SRLG disjointness."""
    if {e.link_id for e in a} & {e.link_id for e in b}:
        return False
    if mode == "node":
        return not ({e.dst for e in a[:-1]} & {e.dst for e in b[:-1]})
    if mode == "srlg":
        groups_a = set().union(*(e.srlgs for e in a))
        groups_b = set().union(*(e.srlgs for e in b))
        return not (groups_a & groups_b)
    return True


def brute_force_best_pair(
    topo: Topology, src: str, dst: str, mode: str, metric: str = "igp"
) -> int | None:
    """Minimum total cost over all disjoint path pairs, or ``None`` if none exists."""
    paths = all_simple_edge_paths(topo, src, dst)
    best: int | None = None
    for i, first in enumerate(paths):
        for second in paths[i + 1 :]:
            if disjoint_by_definition(first, second, mode):
                total = sum(e.metric(metric) for e in first) + sum(e.metric(metric) for e in second)
                if best is None or total < best:
                    best = total
    return best


def reachable_without(
    topo: Topology, src: str, dst: str, links: frozenset[str], nodes: frozenset[str]
) -> bool:
    """Is ``dst`` reachable from ``src`` once the given links/nodes are removed?"""
    if src in nodes or dst in nodes:
        return False
    graph = nx.Graph()
    graph.add_nodes_from(n for n in topo.nodes if n not in nodes)
    for link in topo.links.values():
        if link.id in links or link.a in nodes or link.b in nodes:
            continue
        graph.add_edge(link.a, link.b)
    return bool(nx.has_path(graph, src, dst))
