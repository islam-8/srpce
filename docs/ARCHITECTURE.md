# Architecture

This document explains how SRPCE is organised, why, and how to extend it. For the algorithms see
[`ALGORITHMS.md`](ALGORITHMS.md); for the lab see [`LAB.md`](LAB.md).

## Design principles

1. **One source of truth.** A single `topology.yaml` drives path computation, resilience analysis,
   capacity analysis, the generated router configurations, the lab topology and the lab's
   verification script. Nothing is re-entered by hand, so nothing can drift.
2. **Verified by construction.** The encoder that turns a path into a SID list is *not* trusted.
   Every list is replayed through an independent forwarding simulator and a mismatch raises
   `SrpceError`. The same simulator proves every TI-LFA repair.
3. **Deterministic.** Identical input produces byte-identical output: edges are ordered by id,
   ties are broken by edge id or name, floating-point ranking uses a rounding-based key. This is
   what makes golden-file tests and CI gates possible.
4. **Independent oracles.** Tests compare the engine against implementations that share none of
   its code (networkx, brute-force enumeration, an independent dynamic program, FRR's own parser).
5. **Strict boundaries.** Lower layers never import higher ones (enforced by a test).
6. **Fail loudly and completely.** Input validation collects *all* problems in a document, rejects
   unknown keys and reports them together.

## Layers

```text
                 cli.py ---------> api.py                  interfaces (`serve` starts the API)
                    \                /
                     services.py  render.py                presentation
                          |          |
        generators/*  ----+----------+----                 output
                          |
   placement.py  <-  traffic.py  <-  policy.py             planning
                                        |
                  tilfa.py  <-  segments.py                segment routing
                                   |
        disjoint.py  <-  cspf.py   |                       graph algorithms
                           \       |
                            spf.py                         shortest paths
                              |
                 topology.py -+- model.py   errors.py      data
```

| Layer | Modules | Responsibility |
|---|---|---|
| Data | `errors`, `model`, `topology` | immutable domain objects; YAML/JSON loading with exhaustive validation |
| Shortest paths | `spf` | Dijkstra with all equal-cost parents (ECMP DAG); FIB cache keyed by `(source, metric, failure)` |
| Graph algorithms | `cspf`, `disjoint` | constraints, CSPF, Yen's K-shortest paths, optimal disjoint pairs |
| Segment routing | `segments`, `tilfa` | SID types, ECMP-aware encoder, forwarding simulator; TI-LFA |
| Planning | `policy`, `traffic`, `placement` | intents, SR policies and bandwidth admission; demand routing and failure what-if; placement |
| Presentation | `render`, `services` | text/JSON/Mermaid/DOT; use cases shared by CLI and API |
| Output | `generators/` | FRR and IOS-XR configuration, containerlab topology, lab verification script |
| Interfaces | `api`, `cli` | thin adapters; no business logic. The CLI is the composition root: `serve` imports the API lazily so FastAPI stays an optional dependency |

The rule "a module imports only from strictly lower layers" is checked by
`tests/test_architecture.py`.

## Data model

All domain objects are frozen dataclasses (`slots=True`), so they are hashable, cheap and safe to
share across threads and requests.

- **`Node`**: name, router-id, SID index, role, MSD, site.
- **`Edge`**: *one direction* of a link. The id is `"<node>:<egress interface>"` (for example
  `pe1:eth2`), unique by construction and stable across runs. It carries IGP/TE metric, one-way
  delay, bandwidth, affinities, SRLGs and its adjacency SID. Parallel links are therefore
  first-class.
- **`Link`**: a bidirectional link declared once in YAML, expanding to two `Edge`s.
- **`Path`**: a tuple of edges with derived properties (`nodes`, `cost(metric)`, `delay_us`,
  `srlgs`, `bottleneck_mbps`). Paths are edge sequences, not node sequences, so a path over one of
  two parallel links is distinguishable from one over the other.
- **`Failure`**: sets of failed links and nodes. It doubles as a *pruning set*: the disjoint-pair
  search uses it to express "avoid everything that shares risk with the primary".
- **`Topology`**: immutable graph with deterministic adjacency (`out_edges` sorted by
  `(destination, edge id)`), SRLG index, SID label arithmetic and failure constructors.

SID labels are computed, never stored: `label(node) = SRGB.start + node.sid_index`. The SRGB is
uniform across the domain, which is also what most operators run in practice.

## Control flow of the main use cases

```text
srpce path        load_topology -> compute_path (CSPF) -> encode_path -> verify_encoding -> render
srpce disjoint    load_topology -> compute_disjoint_pair -> encode + verify both paths -> render
srpce tilfa       load_topology -> analyze_tilfa -> (optional) repair_forwards_safely -> render
srpce simulate    load_topology + load_demands -> [place_demands] -> analyze_failures -> render
srpce compile     load_topology + load_intents -> compute_policies -> generators -> files
srpce underlay    load_topology [+ compile] -> frr.render_underlay / clab / verify script -> files
```

`services.py` owns `solve_path` and `solve_disjoint`, so the CLI and the REST API run literally the
same code and return the same data.

## Error model

All intentional failures derive from `SrpceError`:

| Exception | Meaning | CLI exit | HTTP |
|---|---|---|---|
| `TopologyError` | the topology file is malformed or inconsistent | 1 | 400 |
| `ConstraintError` | an invalid request, constraint or input document | 1 | 422 |
| `NoPathError` | well-formed request, but no feasible path or pair exists | 1 | 404 |
| `GenerationError` | configuration could not be generated | 1 | 500 |
| `SrpceError` | anything else raised deliberately (for example a failed self-check) | 1 | 400 |

Anything else is a bug and surfaces as a traceback / HTTP 500.

## Performance characteristics

SPF trees and ECMP DAGs are memoised in `FibCache`/`SpfTree`; the API keeps one cache per loaded
topology and swaps it atomically on reload. The dominant costs are:

- TI-LFA: one SPF per `(PLR, failure)` plus encoder calls per `(PLR, link, destination)`.
- What-if: one SPF per `(source, failure)` and one flow propagation per demand and scenario.
- Encoder: `O(n²)` node-segment validity checks per path of `n` hops, each a cache hit after the
  first SPF from that node.

The example network (8 nodes, 12 links) completes every command in well under a second; networks of
a few hundred nodes are practical for the analysis commands in pure Python.

## Security notes

- YAML is parsed with `yaml.safe_load`; unknown keys are rejected.
- Jinja templates render device configuration with `StrictUndefined`, so a missing variable is an
  error rather than a silent blank line. Interface and instance names are validated before they
  reach a template or a `sysctl` path.
- The REST API has **no authentication**. It binds to localhost by default, the container publishes
  it on `127.0.0.1` only, and the image runs as an unprivileged user. Put a TLS/auth reverse proxy
  in front of it for any wider exposure.

## Extension points

| To add... | Do this |
|---|---|
| A vendor target for SR policies | add a template under `generators/templates/`, a `render_policies` function next to `generators/iosxr.py`, and register the target in `generators/__init__.py` (`POLICY_TARGETS`, `render_policy_configs`); add a golden file under `tests/data/` |
| A constraint | add a field to `cspf.Constraints` (parsing in `from_mapping`, validation in `validate`, description in `describe`) and apply it in `make_edge_filter` (edge level) or `path_satisfies` (path level) |
| A topology source (BGP-LS export, NetBox, ...) | write an adapter that produces the same dictionary `topology_from_dict` accepts; the validator and everything downstream stay unchanged |
| A scenario kind | extend `traffic.failure_scenarios` and `Topology.failure_*` |
| An analysis command | implement it in a planning-layer module, expose it through `services.py` if both front-ends need it, then add a `cmd_*` function and a route |

## Testing strategy

- **Unit tests** for every module, including every validation message.
- **Property tests** on seeded random topologies, with and without parallel links and SRLGs:
  SPF vs networkx; Yen vs networkx and exhaustive enumeration; disjoint pairs vs brute force;
  encoder minimality vs an independent dynamic program; every encoding replayed through the
  simulator; TI-LFA safety, optimality and "unprotected only on partition"; flow conservation.
- **Golden files** for the IOS-XR output and the complete committed lab (`tests/test_lab.py`
  regenerates it and compares byte for byte).
- **External validation**: every generated FRR configuration is passed through FRR's own parser
  when `vtysh` is installed (and unconditionally in CI).
- **Documentation tests**: the README's command examples are executed and compared, and relative
  links in the documentation must resolve.
- **Architecture fitness**: the layering rule above.

Coverage is measured with branch coverage and CI fails below 90 %; dead code is removed rather than
excluded.
