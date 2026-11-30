# SRPCE: Segment Routing Path Computation & TI-LFA Resilience Planner

[![CI](https://github.com/islam-8/srpce/actions/workflows/ci.yml/badge.svg)](https://github.com/islam-8/srpce/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)
![Typed: mypy strict](https://img.shields.io/badge/typed-mypy%20strict-informational.svg)
![Lint: ruff](https://img.shields.io/badge/lint-ruff-informational.svg)

**SRPCE is a vendor-neutral planning engine for SR-MPLS backbones.** From one YAML description of
a network (IGP/TE metrics, delay, bandwidth, affinities, SRLGs, SIDs) it computes constrained and
*provably optimal* disjoint paths, compresses them into **minimal, ECMP-correct SID lists that it
verifies by simulating the forwarding plane**, proves **TI-LFA** protection (RFC 9855) for every
link, node and SRLG failure, finds the single failures that would congest the network, places
bandwidth-aware SR policies, and renders **FRRouting** and **Cisco IOS-XR** configuration. The same
source of truth also drives a reproducible **containerlab/FRR lab** and a **REST API**.

- [Problem statement](#problem-statement)
- [What you get](#what-you-get)
- [Architecture](#architecture)
- [The example network](#the-example-network)
- [Prerequisites](#prerequisites) · [Quick start](#quick-start)
- [A tour of the tool](#a-tour-of-the-tool)
- [Input formats](#input-formats) · [Exit codes](#exit-codes)
- [REST API](#rest-api) · [The lab](#the-lab-containerlab--frr)
- [How it works](#how-it-works) · [Quality and verification](#quality-and-verification)
- [Scope and limitations](#scope-and-limitations) · [Repository layout](#repository-layout)
- [Standards](#standards) · [Contributing](#contributing) · [License](#license)

## Problem statement

Segment Routing replaces the per-LSP state of RSVP-TE with a label stack computed at the head-end,
and that shift moves hard problems out of the protocol and into planning:

1. **A path is a label stack, and a label stack is not a path.** A node SID is forwarded along
   *every* IGP shortest path (ECMP), so "go via X" can only be expressed by one SID when the shortest
   path is unique. Anything else needs adjacency SIDs or extra node SIDs, and the depth is capped by
   the hardware's Maximum SID Depth (MSD). Getting the stack wrong silently sends traffic over a
   different path.
2. **Resilience is a property you must prove, not assume.** TI-LFA is designed to repair any
   single failure within tens of milliseconds (the classic 50 ms target), but *which* destinations are repaired, with how many labels, over which
   backup path, and whether that fits the MSD of the repairing router, is only knowable by
   computing it. Shared-risk link groups (one duct, several links) make the naive answer wrong.
3. **Capacity planning is failure planning.** A network at 65 % in the steady state can sit at
   126 % after one link failure. Operators need to know that *before* a maintenance window, as an
   automated check, not from a spreadsheet.
4. **Intent has to become configuration.** The same computation must end up as vendor syntax
   without hand-copying labels.

SRPCE does these four things with one deterministic, testable codebase: library, CLI, REST API
and lab. Its checks can gate a change in CI (`--fail-on-gaps`, `--fail-on-violation`).

## What you get

| Capability | Command | Question it answers |
|---|---|---|
| Constrained path computation | `srpce path` | Best path under metric, bandwidth, affinity, SRLG, waypoint, hop and delay limits, as the *shortest* SID list that really forces it |
| Optimal disjoint pairs | `srpce disjoint` | The provably cheapest link-, node- or SRLG-disjoint pair, even where "delete the shortest path and retry" fails |
| TI-LFA coverage | `srpce tilfa` | For every (PLR, protected link, destination): repair list, backup path, label depth vs. MSD |
| Failure what-if | `srpce simulate` | Utilisation under every single link, node and SRLG failure; exit-code gate for CI |
| Bandwidth-aware placement | `srpce place` | The fewest SR policies needed to bring every link under a target utilisation |
| Intent to configuration | `srpce compile` | Declarative intents to verified SR policies to FRR / IOS-XR configuration |
| Reproducible lab | `srpce underlay` | IS-IS + SR + TI-LFA configs for FRR, a containerlab topology and a verification script |
| Northbound API | `srpce serve` | Everything above over HTTP with OpenAPI documentation |

What makes it more than a path calculator:

- **Self-verifying.** Every segment list is replayed hop by hop through an independent forwarding
  simulator before it is returned; a mismatch is an error, never a wrong answer.
- **ECMP-correct.** The encoder knows node SIDs follow all equal-cost branches. It offers an
  *exact* mode (pin one path) and an *ECMP-safe* mode (a node SID is accepted only if every
  branch it can take is acceptable).
- **TI-LFA by construction.** Repairs follow the post-convergence path and are proven safe against
  the *pre*-convergence forwarding tables with the failure applied.
- **Exact where it claims to be.** Disjoint-pair optimality is cross-checked against brute-force
  enumeration, SPF against networkx, and segment-list length against an independent dynamic
  program.
- **Deterministic.** The same input yields byte-identical output (golden-file tested).
- **One source of truth.** `topology.yaml` drives the analysis, the router configurations, the lab
  and its verification script.

## Architecture

```mermaid
flowchart LR
    subgraph IN["Inputs (YAML)"]
        T["<b>topology.yaml</b><br/>links, metrics, delay, bandwidth<br/>affinities, SRLGs, SIDs"]
        D["<b>demands.yaml</b><br/>traffic matrix (Mbps)"]
        I["<b>intents.yaml</b><br/>SR policy intents"]
    end

    subgraph CORE["srpce core: pure Python, deterministic, self-verifying"]
        L["Loader and validator"] --> G["Directed multigraph<br/>ECMP shortest-path DAGs"]
        G --> C["CSPF, Yen K-shortest<br/>optimal disjoint pairs"]
        G --> F["TI-LFA<br/>link, node, SRLG"]
        C --> E["Segment encoder<br/>ECMP-aware, minimal SID list"]
        F --> E
        E <--> S["Forwarding simulator<br/>independent proof"]
        G --> W["Failure what-if<br/>bandwidth-aware placement"]
        E --> P["SR policy compiler"]
    end

    subgraph OUT["Interfaces and outputs"]
        CLI["<b>srpce CLI</b><br/>exit-code gates for CI"]
        API["<b>REST API</b><br/>OpenAPI at /docs"]
        CFG["<b>FRR and IOS-XR</b><br/>configuration"]
        LAB["<b>containerlab FRR lab</b><br/>plus verify script"]
    end

    T --> L
    D --> W
    I --> P
    P --> CFG
    CFG --> LAB
    CORE --- CLI
    CORE --- API
```

The core (`src/srpce`) has no I/O beyond reading input files; the CLI and the API are thin layers
over the same `services` module, so they cannot disagree. See
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the module map and
[`docs/ALGORITHMS.md`](docs/ALGORITHMS.md) for the algorithms and their correctness arguments.

## The example network

`examples/backbone.yaml` is **carrier-core-8**: eight routers in two redundant planes, built to
exercise every feature.

```console
$ srpce show -t examples/backbone.yaml
Topology carrier-core-8: 8 nodes, 12 links (24 directed edges), SRGB 16000-23999, 2 SRLG(s)
Affinities: interplane, lowlat, plane-a, plane-b

node  role  router-id  sid  label  msd  site
----  ----  ---------  ---  -----  ---  -----
p1    P     10.0.0.11   11  16011    8  West
p2    P     10.0.0.12   12  16012    8  West
p3    P     10.0.0.13   13  16013    8  East
p4    P     10.0.0.14   14  16014    8  East
pe1   PE    10.0.0.1     1  16001    8  West
pe2   PE    10.0.0.2     2  16002    8  East
pe3   PE    10.0.0.3     3  16003    4  North
pe4   PE    10.0.0.4     4  16004    4  South

link  a         b                subnet  igp  te  delay_us  bandwidth  affinity    srlg
----  --------  --------  -------------  ---  --  --------  ---------  ----------  ----
L01   pe1:eth1  p1:eth1    10.10.1.0/31   10  10       500       100G  plane-b     -
L02   pe1:eth2  p2:eth1    10.10.2.0/31   10  10       500       100G  plane-a     20
L03   p1:eth2   p2:eth2    10.10.3.0/31   10  10      1000       100G  interplane  -
L04   p2:eth3   pe3:eth1   10.10.4.0/31   10  10      2000        40G  plane-a     -
L05   pe3:eth2  p3:eth1    10.10.5.0/31   10  10      2000        40G  plane-a     10
L06   p3:eth2   p4:eth1    10.10.6.0/31   10  10      1000       100G  interplane  -
L07   p4:eth2   pe4:eth1   10.10.7.0/31   10  10      2000        40G  plane-b     10
L08   pe4:eth2  p1:eth3    10.10.8.0/31   10  10      2000        40G  plane-b     -
L09   p2:eth4   p4:eth3    10.10.9.0/31   25  25      3000       100G  lowlat      -
L10   pe2:eth1  p3:eth3   10.10.10.0/31   10  10       500       100G  plane-a     -
L11   pe2:eth2  p4:eth4   10.10.11.0/31   10  10       500       100G  plane-b     -
L12   pe1:eth3  p2:eth5   10.10.12.0/31   15  15       700       100G  plane-a     20
```

```mermaid
graph LR
  n_p1["p1<br/>10.0.0.11<br/>SID 16011"]
  n_p2["p2<br/>10.0.0.12<br/>SID 16012"]
  n_p3["p3<br/>10.0.0.13<br/>SID 16013"]
  n_p4["p4<br/>10.0.0.14<br/>SID 16014"]
  n_pe1(["pe1<br/>10.0.0.1<br/>SID 16001"])
  n_pe2(["pe2<br/>10.0.0.2<br/>SID 16002"])
  n_pe3(["pe3<br/>10.0.0.3<br/>SID 16003"])
  n_pe4(["pe4<br/>10.0.0.4<br/>SID 16004"])
  n_pe1 ---|"L01: 10 / 100G"| n_p1
  n_pe1 ---|"L02: 10 / 100G / SRLG 20"| n_p2
  n_p1 ---|"L03: 10 / 100G"| n_p2
  n_p2 ---|"L04: 10 / 40G"| n_pe3
  n_pe3 ---|"L05: 10 / 40G / SRLG 10"| n_p3
  n_p3 ---|"L06: 10 / 100G"| n_p4
  n_p4 ---|"L07: 10 / 40G / SRLG 10"| n_pe4
  n_pe4 ---|"L08: 10 / 40G"| n_p1
  n_p2 ---|"L09: 25 / 100G"| n_p4
  n_pe2 ---|"L10: 10 / 100G"| n_p3
  n_pe2 ---|"L11: 10 / 100G"| n_p4
  n_pe1 ---|"L12: 15 / 100G / SRLG 20"| n_p2
```

What the network is designed to show:

- **ECMP.** `pe1 -> pe2` has two equal-cost paths (cost 40), one per plane.
- **Low latency.** The chord `L09` is expensive in the IGP (25) but has the lowest delay, so the
  delay-optimal path differs from the IGP path.
- **Shared risk.** `L05` and `L07` share a duct (SRLG 10): the two planes are link-disjoint but not
  SRLG-disjoint. `L02` and `L12` (parallel circuits pe1-p2) share SRLG 20.
- **Parallel links.** Only an *adjacency SID* can select one of two parallel links.
- **Capacity.** The 40G ring links are the bottleneck. The matrix in `examples/demands.yaml` keeps
  the healthy network below 65 % while several single failures push it past 100 %.
- **MSD.** `pe3` and `pe4` can impose only 4 labels, the others 8.

## Prerequisites

| Needed for | Requirement |
|---|---|
| Everything | Python **3.10 or newer** and `pip` |
| REST API | `fastapi` and `uvicorn` (installed by the `api` / `dev` extras) |
| Development | `pytest`, `ruff`, `mypy`, `networkx`, `httpx` (installed by the `dev` extra) |
| Lab (optional) | Linux host with Docker, [containerlab](https://containerlab.dev) and the kernel modules `mpls_router`, `mpls_iptunnel` |
| FRR syntax check (optional) | FRRouting installed locally (`vtysh`); used by `make frr-syntax` and the lab tests |
| Container image (optional) | Docker |

## Quick start

```bash
# from the repository root
make venv                       # creates .venv and installs the package with dev tools
source .venv/bin/activate
make check                      # ruff + mypy --strict + pytest with coverage
srpce validate -t examples/backbone.yaml
make demo                       # a tour of the main commands
```

Without `make`:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest
```

## A tour of the tool

Every `$ srpce ...` block below is executed by the test-suite (`tests/test_readme.py`) and compared
with the real output, so this section cannot drift from the code.

### Validate

The loader reports *all* problems at once and checks addressing, SIDs, adjacency-SID uniqueness
and connectivity.

```console
$ srpce validate -t examples/backbone.yaml
OK: carrier-core-8 is valid: 8 nodes, 12 links, 2 SRLG(s), SRGB 16000-23999
```

### Constrained paths and the SID lists that realise them

By default the segment list is **exact**: it forces precisely the computed path. Here the
bottom-plane member of the ECMP pair needs two labels, because the single node SID of `pe2` would
also use the top plane.

```console
$ srpce path -t examples/backbone.yaml pe1 pe2
constraints: metric=igp
pe1 -> p1 -> pe4 -> p4 -> pe2
  cost 40 (igp); igp 40, delay 5000us, 4 hops, bottleneck 40G
  segment list (exact, 2 label(s)): [16014, 16002]
    1. node p4 (16014)
    2. node pe2 (16002)
```

If load-balancing over every equal-cost path is acceptable, `--ecmp` collapses it to one label:

```console
$ srpce path -t examples/backbone.yaml pe1 pe2 --ecmp
constraints: metric=igp
pe1 -> p1 -> pe4 -> p4 -> pe2
  cost 40 (igp); igp 40, delay 5000us, 4 hops, bottleneck 40G
  segment list (ecmp-safe, 1 label(s)): [16002]
    1. node pe2 (16002)
  the segment list expands to 2 equal-cost forwarding paths
```

A different metric gives a different path. The chord is the lowest-delay route:

```console
$ srpce path -t examples/backbone.yaml pe1 pe2 --metric delay
constraints: metric=delay
pe1 -> p2 -> p4 -> pe2
  cost 4000 (delay); igp 45, delay 4000us, 3 hops, bottleneck 100G
  segment list (exact, 3 label(s)): [16012, 16014, 16002]
    1. node p2 (16012)
    2. node p4 (16014)
    3. node pe2 (16002)
```

When a path must use one specific link of a parallel pair, only an **adjacency SID** can express it:

```console
$ srpce path -t examples/backbone.yaml pe1 pe3 --exclude-link L02
constraints: metric=igp exclude-links=L02
pe1 -> p2 -> pe3
  cost 25 (igp); igp 25, delay 2700us, 2 hops, bottleneck 40G
  segment list (exact, 2 label(s)): [24002, 16003]
    1. adj pe1->p2 via eth3 (24002)
    2. node pe3 (16003)
```

The full constraint set (`--bandwidth`, `--include-any/--include-all/--exclude-any`,
`--exclude-node`, `--exclude-link`, `--exclude-srlg`, `--via`, `--max-hops`, `--max-delay-us`,
`--max-cost`, `--metric igp|te|delay`) is listed by `srpce path --help`.

### Disjoint path pairs

The cheapest link-disjoint pair uses both planes (total cost 80). Because `L05` and `L07` share a
duct, the cheapest **SRLG**-disjoint pair has to leave a plane and use the chord (total cost 95):

```console
$ srpce disjoint -t examples/backbone.yaml pe1 pe2 --mode srlg
srlg-disjoint pair, total igp cost 95 (optimal)
primary:
pe1 -> p1 -> pe4 -> p4 -> pe2
  cost 40 (igp); igp 40, delay 5000us, 4 hops, bottleneck 40G
  segment list (exact, 2 label(s)): [16014, 16002]
    1. node p4 (16014)
    2. node pe2 (16002)
secondary:
pe1 -> p2 -> p4 -> p3 -> pe2
  cost 55 (igp); igp 55, delay 5000us, 4 hops, bottleneck 100G
  segment list (exact, 4 label(s)): [16012, 16014, 16013, 16002]
    1. node p2 (16012)
    2. node p4 (16014)
    3. node p3 (16013)
    4. node pe2 (16002)
```

### TI-LFA coverage

For every router acting as point of local repair, every protected link and every destination that
uses it, SRPCE computes the repair the router would install and proves it safe:

```console
$ srpce tilfa -t examples/backbone.yaml
TI-LFA link-protection analysis: carrier-core-8
  (PLR, protected link, destination) triples : 62
  repaired with a segment list               : 50
  protected by an ECMP alternative           : 12
  unprotected                                : 0
  coverage                                   : 100.0%
  repair depth                               : 1 label: 44, 2 labels: 6  (avg 1.12, max 2)
  repair shapes                              : adjacency: 4, distant-pq: 6, ecmp: 12, pq-node: 40
  average backup-path stretch                : +15.4 IGP cost
  MSD violations                             : 0
```

Zoom in on one entry. Link `L02` is protected by the *parallel* circuit `L12`, which is reachable
only through its adjacency SID (24002):

```console
$ srpce tilfa -t examples/backbone.yaml --plr pe1 --dst pe3
PLR pe1, protected link L02 (pe1:eth2->p2), destination pe3, link protection
  primary IGP cost 20
  post-convergence path pe1->p2->pe3 (cost 25, +5)
  repair list (adjacency, 1 label(s)): [24002]
    1. adj pe1->p2 via eth3 (24002)
  followed by the original destination node SID (already in the packet)
```

`--protection srlg` takes the shared duct into account (the repair avoids `L12` because it would
fail together with `L02`); `--protection node` protects against loss of the neighbouring router.
`--fail-on-gaps` turns the analysis into a CI gate: it exits with status 3 if any destination is
unprotected or any repair needs more labels than the repairing router's MSD allows.

### Failure what-if

Route the traffic matrix over the network after every single link, node and SRLG failure
(post-convergence IGP, ECMP-split flows) and list the damage:

```console
$ srpce simulate -t examples/backbone.yaml -d examples/demands.yaml --top 6
Failure what-if analysis: carrier-core-8 (threshold 80.0%)
Baseline: max utilisation 64.8% on p2:eth3->pe3; 0 link(s) above threshold

scenario  max util  worst link    overloaded  unroutable  excluded  fallback
--------  --------  ------------  ----------  ----------  --------  --------
link:L04    126.0%  pe4:eth1->p4           4           0         0         0
link:L07    126.0%  p2:eth3->pe3           4           0         0         0
node:p2     126.0%  pe4:eth1->p4           4           0         0         0
node:p4     126.0%  p2:eth3->pe3           4           0         0         0
link:L01     99.8%  p2:eth3->pe3           2           0         0         0
link:L11     99.8%  p2:eth3->pe3           2           0         0         0
... 16 more scenario(s) not shown

15 of 22 scenarios violate the 80.0% threshold; worst: link:L04 at 126.0%
```

`--fail-on-violation` exits with status 3 if any scenario exceeds the threshold. Demands whose
source or destination router is the one that failed are listed as *excluded*, not as violations.

### Bandwidth-aware placement

Many operators plan healthy links to stay below roughly 60 % so that a failure does not saturate
the survivors. `place` steers as few demands as necessary over SR policies to get there:

```console
$ srpce place -t examples/backbone.yaml -d examples/demands.yaml --max-util 0.6
Bandwidth-aware placement: carrier-core-8 (target 60.0% per link)
  before: max utilisation 64.8%, 2 link(s) above target
  after : max utilisation 55.1%, 0 link(s) above target
  steered demands / SR policies: 1

policy pe1-to-pe2-100  pe1 -> pe2  color 100  bsid 30000  reserved bandwidth 28G
  [200] primary      igp=45     pe1 -> p2 -> p4 -> pe2
        labels [16012, 16014, 16002]
  [ 50] igp-fallback igp=40     pe1 -> p1 -> pe4 -> p4 -> pe2
        labels [16002]  (ecmp-safe: every equal-cost path)

steering: d01 -> pe1-to-pe2-100
```

One demand moves onto the idle chord with a three-label list; healthy utilisation drops from
64.8 % to 55.1 %. Add `--target frr` or `--target iosxr` (and `--out DIR`) to render configuration.
`srpce simulate --place` repeats the failure analysis with those policies in place.

### Intents to SR policies to configuration

`examples/intents.yaml` states what each policy must achieve. `compile` computes the policies
(reserving bandwidth sequentially, like a real PCE's admission control) and prints them:

```console
$ srpce compile -t examples/backbone.yaml -i examples/intents.yaml
policy PE1-PE2-LOWLAT  pe1 -> pe2  color 100  bsid 30000  reserved bandwidth 10G
  [200] primary      delay=4000   pe1 -> p2 -> p4 -> pe2
        labels [16012, 16014, 16002]
  [100] backup       delay=6000   pe1 -> p1 -> p2 -> pe3 -> p3 -> pe2
        labels [16011, 16003, 16002]
  [ 50] igp-fallback igp=40     pe1 -> p1 -> pe4 -> p4 -> pe2
        labels [16002]  (ecmp-safe: every equal-cost path)

policy PE2-PE1-PLANE-B  pe2 -> pe1  color 200  bsid 30001  reserved bandwidth 8G
  [200] primary      igp=40     pe2 -> p4 -> pe4 -> p1 -> pe1
        labels [16011, 16001]
  [ 50] igp-fallback igp=40     pe2 -> p3 -> pe3 -> p2 -> pe1
        labels [16001]  (ecmp-safe: every equal-cost path)

policy PE3-PE4-AVOID-SRLG10  pe3 -> pe4  color 300  bsid 30002  reserved bandwidth 2G
  [200] primary      igp=30     pe3 -> p2 -> p1 -> pe4
        labels [16011, 16004]

policy PE1-PE3-AVOID-L02  pe1 -> pe3  color 400  bsid 30003  reserved bandwidth 1G
  [200] primary      igp=25     pe1 -> p2 -> pe3
        labels [24002, 16003]

policy PE1-PE4-VIA-P2  pe1 -> pe4  color 500  bsid 30004  reserved bandwidth none
  [200] primary      igp=30     pe1 -> p2 -> p1 -> pe4
...
```

Render vendor configuration with `--target frr` (FRR `pathd`) or `--target iosxr`:

```console
$ srpce compile -t examples/backbone.yaml -i examples/intents.yaml --target frr
# ===== pe1.frr.conf =====
! SR-TE policies computed by SRPCE (explicit candidate paths, MPLS labels)
segment-routing
 traffic-eng
  ! PE1-PE2-BEST-EFFORT / primary: pe1 -> p1 -> pe4 -> p4 -> pe2 (igp 40), ecmp-safe: traffic follows every equal-cost path
  segment-list PE1-PE2-BEST-EFFORT-primary
   index 10 mpls label 16002
  exit
  ! PE1-PE2-LOWLAT / primary: pe1 -> p2 -> p4 -> pe2 (delay 4000)
  segment-list PE1-PE2-LOWLAT-primary
   index 10 mpls label 16012
   index 20 mpls label 16014
   index 30 mpls label 16002
  exit
  ! PE1-PE2-LOWLAT / backup: pe1 -> p1 -> p2 -> pe3 -> p3 -> pe2 (delay 6000)
  segment-list PE1-PE2-LOWLAT-backup
   index 10 mpls label 16011
   index 20 mpls label 16003
   index 30 mpls label 16002
  exit
  ! PE1-PE2-LOWLAT / igp-fallback: pe1 -> p1 -> pe4 -> p4 -> pe2 (igp 40), ecmp-safe: traffic follows every equal-cost path
  segment-list PE1-PE2-LOWLAT-igp-fallback
   index 10 mpls label 16002
  exit
  ! PE1-PE3-AVOID-L02 / primary: pe1 -> p2 -> pe3 (igp 25)
  segment-list PE1-PE3-AVOID-L02-primary
   index 10 mpls label 24002
   index 20 mpls label 16003
  exit
  ! PE1-PE4-VIA-P2 / primary: pe1 -> p2 -> p1 -> pe4 (igp 30)
...
```

### Lab configuration

```bash
make lab-configs      # = srpce underlay -t ... -i ... -o lab/configs --clab ... --verify-script ...
```

generates, for each of the eight routers, a complete FRR configuration (IS-IS level 2 with
SR-MPLS, node SIDs, TI-LFA, static adjacency-SID cross-connects, SR-TE policies at their
head-ends), the containerlab topology and a verification script. See [The lab](#the-lab-containerlab--frr).

## Input formats

### Topology (`topology.yaml`)

```yaml
name: carrier-core-8
srgb: {start: 16000, end: 23999}      # domain-wide; node SID label = start + sid_index
adj_sid_base: 24000                   # first automatically allocated adjacency-SID label

nodes:
  - {name: pe1, router_id: 10.0.0.1, sid_index: 1, role: PE, msd: 8, site: West}

links:
  - id: L02
    a: {node: pe1, interface: eth2}
    b: {node: p2,  interface: eth1}
    subnet: 10.10.2.0/31
    igp_metric: 10
    delay_us: 500
    bandwidth_mbps: 100000
    affinity: [plane-a]
    srlg: [20]
```

| Key | Required | Meaning |
|---|---|---|
| `nodes[].name`, `router_id`, `sid_index` | yes | unique name, IPv4 loopback, SID index inside the SRGB |
| `nodes[].role`, `msd`, `site` | no | `P`/`PE`/`RR`/`ABR`/`ASBR` (default `P`); labels the node can impose (default 8) |
| `links[].a`, `b` | yes | `{node, interface}` endpoints; every link is declared once and expands to two directed edges |
| `links[].subnet` | yes | `/31` or `/30`; the first usable address belongs to `a` |
| `links[].igp_metric` | yes | 1 to 16777214 |
| `links[].bandwidth_mbps` | yes | capacity in Mbps |
| `links[].te_metric` | no | defaults to `igp_metric` |
| `links[].delay_us` | no | one-way delay in microseconds, default 1 |
| `links[].affinity` | no | list of affinity (admin-group) names |
| `links[].srlg` | no | list of shared-risk group ids |
| `links[].adj_sid` | no | `{a: label, b: label}` to pin adjacency SIDs; otherwise allocated per node |
| `links[].id` | no | defaults to `a-b` (`a-b-2` for parallel links) |

Unknown keys are rejected, so typos cannot silently change a result.

### Demands (`demands.yaml`)

```yaml
demands:
  - {name: d01, src: pe1, dst: pe2, mbps: 28000}
```

### Policy intents (`intents.yaml`)

```yaml
policies:
  - name: PE1-PE2-LOWLAT
    headend: pe1
    endpoint: pe2
    color: 100
    bandwidth_mbps: 10000        # reserved on the primary path (first-come-first-served)
    constraints: {metric: delay, max_delay_us: 7000}
    disjoint: srlg               # none | link | node | srlg: adds an optimal diverse backup
    fallback_igp: true           # adds a lowest-preference candidate that follows the IGP
    encode: exact                # exact | ecmp-safe
    binding_sid: 30000           # optional; otherwise allocated from 30000
```

Candidate-path preferences are fixed: primary 200, backup 100, IGP fallback 50 (highest wins).
`constraints` accepts `metric`, `bandwidth_mbps`, `include_any`, `include_all`, `exclude_any`,
`exclude_nodes`, `exclude_links`, `exclude_srlgs`, `via`, `max_hops`, `max_delay_us`, `max_cost`.
Affinity semantics follow RFC 3209: *exclude-any* rejects a link carrying any listed affinity,
*include-any* needs at least one, *include-all* needs all.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | success |
| 1 | invalid input, or no feasible result (for example no path satisfies the constraints) |
| 2 | command-line usage error |
| 3 | an analysis gate failed (`tilfa --fail-on-gaps`, `simulate --fail-on-violation`) |

## REST API

```bash
srpce serve -t examples/backbone.yaml -d examples/demands.yaml -i examples/intents.yaml
# or:  make serve   |   docker compose up --build
```

Interactive documentation is served at `http://127.0.0.1:8080/docs`. The API is unauthenticated and
binds to localhost by default; put it behind a TLS/auth proxy before exposing it.

| Method and path | Purpose |
|---|---|
| `GET /healthz` | liveness and loaded topology |
| `GET /v1/topology` | the topology as JSON |
| `POST /v1/topology/reload` | re-read the input files (a failed reload keeps the last good state) |
| `POST /v1/paths` | constrained path and verified SID list |
| `POST /v1/paths/disjoint` | optimal disjoint pair |
| `GET /v1/tilfa?protection=link&plr=&dst=&detail=` | TI-LFA coverage |
| `POST /v1/simulate` | failure what-if (optionally with placement) |
| `POST /v1/place` | bandwidth-aware placement (optionally rendering configuration) |
| `POST /v1/compile` | intents to SR policies and configuration |

```bash
curl -s http://127.0.0.1:8080/healthz
# {"status":"ok","version":"1.0.0","topology":"carrier-core-8","nodes":8,"links":12}

curl -s -X POST http://127.0.0.1:8080/v1/paths -H 'content-type: application/json' \
     -d '{"src": "pe1", "dst": "pe2", "constraints": {"metric": "delay"}}'
# (excerpt of the response)
# {"src": "pe1", "dst": "pe2", "encode_mode": "exact",
#  "path": {"nodes": ["pe1", "p2", "p4", "pe2"], "hops": 3, "cost": 4000, "metric": "delay",
#           "igp_cost": 45, "delay_us": 4000, "bottleneck_mbps": 100000, "srlgs": [20]},
#  "labels": [16012, 16014, 16002], ...}
```

Errors are JSON with a stable shape. Requests that are well-formed but unsatisfiable return `404`
(`NoPathError`), invalid requests return `422` (`ConstraintError`), and an unreadable topology
returns `400` (`TopologyError`):

```json
{"error": "NoPathError", "detail": "no path pe1 -> pe2 satisfies: metric=igp include-all=plane-a,plane-b"}
```

## The lab (containerlab + FRR)

Linux host setup (first time only):

```bash
sudo systemctl enable --now docker
bash -c "$(curl -sL [https://get.containerlab.dev](https://get.containerlab.dev))"
```

Deploy, wait for IS-IS adjacencies and MPLS label tables to converge, then verify:

```bash
make lab-up           # modprobe mpls_router mpls_iptunnel; containerlab deploy
sleep 15              # allow IS-IS L2 convergence and pathd policy activation
make lab-verify       # 70 checks: adjacencies, node SIDs, SR-TE policies
make lab-down
```

> **FRR image note:** Default image is pinned to `quay.io/frrouting/frr:10.3.1` because
> FRR 10.4.0 and 10.5.5 hit a `pathd` abort (SIGABRT) when loading SR-TE policy names.

The lab boots one FRRouting container per router using the configuration SRPCE generated. FRR's
IS-IS allocates adjacency SIDs dynamically (it offers no command to choose their values in the
versions this project targets), so the generated configuration programs static pop-and-forward
cross-connects (`mpls lsp`) at the label values from `topology.yaml`; this makes the labels in
the computed SID lists valid on the wire. [`docs/LAB.md`](docs/LAB.md) walks through
failure experiments (take a link down and compare FRR's TI-LFA behaviour with `srpce tilfa`).

## How it works

| Stage | Technique |
|---|---|
| SPF | Dijkstra on a directed multigraph that records *all* equal-cost parents, giving the ECMP forwarding DAG |
| Constrained paths | prune edges by affinity, SRLG, bandwidth, node/link exclusion; Yen's K-shortest-paths enumerates candidates for hop/delay/cost limits; waypoints chain loop-free legs |
| Disjoint pairs | enumerate primaries in cost order, best secondary in the graph minus the primary's shared-risk set; stops exactly when no remaining primary can improve the pair |
| Segment encoding | greedy farthest-reach: extend a node SID while its ECMP DAG equals the target sub-path (or all branches are acceptable), else use an adjacency SID. Prefix-closed validity makes it minimal |
| Verification | an independent hop-by-hop simulator replays every SID list; the pre- and post-convergence forwarding tables are modelled separately |
| TI-LFA | post-convergence path per (PLR, protected element, destination), encoded so no node SID can cross the failed element in the pre-failure FIB; ECMP alternatives detected; link, node and SRLG modes |
| What-if | ECMP flow splitting per next hop; SR policies follow their active candidate path and fall back to the IGP when invalid |
| Placement | greedy: move the largest contributor of the most loaded link onto a CSPF path with enough residual capacity; terminates after at most one move per demand |

[`docs/ALGORITHMS.md`](docs/ALGORITHMS.md) gives the definitions, the correctness arguments and the
relation to the P-space/Q-space construction of RFC 9855.

## Quality and verification

```bash
make check      # ruff lint + format check, mypy --strict, pytest with coverage (fails below 90 %)
```

The suite has more than a thousand tests, and most of its strength comes from checking the engine
against *independent* implementations rather than against itself:

| What | Oracle |
|---|---|
| SPF distances, ECMP path sets, DAG edges, first hops | networkx on 25 random topologies × 3 metrics, every source and destination |
| Yen K-shortest paths | networkx; exhaustive enumeration of every simple path (with and without parallel links) |
| Disjoint pair optimality (link, node, SRLG) | brute force over all simple-path pairs on 135 random cases (parallel links, SRLGs, delay metric) |
| Segment-list minimality | an independent dynamic program using networkx for node-SID validity |
| Segment-list correctness | replay through the forwarding simulator must give exactly the intended path set |
| TI-LFA safety and optimality | simulation with pre-convergence FIBs and the failure applied; networkx post-failure distances; "unprotected only if the failure partitions the network" |
| Flow conservation | per-node balance of ECMP-split loads on random graphs |
| Generated FRR configuration | every router config is run through FRR's own parser (`vtysh --dryrun`) |
| Committed lab files | regenerated and compared byte for byte on every test run |
| This README | the `$ srpce ...` blocks are executed and compared with their printed output |

### Verification status

| Area | Status |
|---|---|
| Engine, CLI, API, generators (over a thousand tests, 100 % line and branch coverage at release) | passed on Python 3.12 |
| `ruff` (lint and format) and `mypy --strict` | clean |
| Wheel build, install into a clean virtualenv, CLI, templates and API import | verified |
| REST API against a live `uvicorn` server | verified |
| FRR configuration syntax (FRR 8.4.4 `vtysh --dryrun`, all 8 routers) | accepted |
| Mermaid diagrams | parsed with the Mermaid parser and rendered |
| **Lab runtime** (containerlab 0.83.0 + FRR 10.3.1) | verified on Linux (70/70 checks passed: IS-IS, MPLS Node SIDs, active SR-TE policies, live link-down TI-LFA failover) |
| **IOS-XR output** | follows the documented `segment-routing traffic-eng` syntax; **not validated on a device** |
| **Container image** | built and verified via `docker compose up --build` (`/healthz` and `/v1/paths`) |
| Python 3.10, 3.11, 3.13 | only 3.12 was executed locally; CI runs the 3.10 to 3.13 matrix (code, ruff and mypy target 3.10) |

## Scope and limitations

SRPCE is an **offline planning and verification engine** with an API, not a live controller:

- Input is a YAML description. It does not speak BGP-LS, IS-IS, BMP or PCEP, so it does not learn
  the network or push policies by itself; generated configuration is applied by your tooling.
- One IGP level/domain, IPv4, SR-MPLS only (no SRv6, no Flex-Algo). The SRGB is uniform across the
  domain. Link attributes are symmetric in the YAML (the engine itself works on directed edges).
- Failure analysis covers **single** failures (link, node, SRLG). Traffic is a static matrix with
  equal ECMP splitting per next hop; there is no queueing, microburst or multi-failure model.
- Placement is a deterministic greedy heuristic, not an optimal multi-commodity-flow solver. It
  never makes a link worse and reports any link it could not relieve.
- TI-LFA results show *a* valid post-convergence repair. A vendor implementation may break ties
  between equal-cost post-convergence paths differently, so labels can differ while the behaviour
  (post-convergence path, loop freedom) is the same.
- Policy admission reserves bandwidth on the primary path only, in the order intents are listed.
- Steering traffic into a policy (BGP colour, static routes, binding SID) is outside the generated
  configuration.

## Repository layout

```text
.
|-- src/srpce/
|   |-- model.py          nodes, directed edges, links, paths, failures, topology
|   |-- topology.py       YAML/JSON loader with exhaustive validation
|   |-- spf.py            Dijkstra with ECMP DAGs, FIB cache
|   |-- cspf.py           constraints, CSPF, Yen K-shortest paths
|   |-- disjoint.py       optimal link/node/SRLG-disjoint pairs
|   |-- segments.py       SID types, ECMP-aware encoder, forwarding simulator
|   |-- tilfa.py          TI-LFA protection and coverage analysis
|   |-- policy.py         SR policies, intents, bandwidth admission
|   |-- traffic.py        demands, ECMP load propagation, failure what-if
|   |-- placement.py      bandwidth-aware policy placement
|   |-- services.py       use cases shared by the CLI and the API
|   |-- render.py         text, JSON, Mermaid and DOT output
|   |-- cli.py, api.py    command line and REST API
|   `-- generators/       FRR and IOS-XR generators and their Jinja templates
|-- examples/             topology, traffic matrix and policy intents
|-- lab/                  generated FRR configs, containerlab topology, verify script
|-- docs/                 ARCHITECTURE.md, ALGORITHMS.md, LAB.md
|-- tests/                unit, property, golden-file and integration tests
|-- Dockerfile, docker-compose.yml, Makefile, pyproject.toml
`-- .github/workflows/ci.yml
```

## Standards

SRPCE implements concepts from: RFC 8402 (Segment Routing architecture), RFC 8660 (SR with the
MPLS data plane), RFC 8667 (IS-IS extensions for SR), RFC 9256 (SR Policy architecture),
RFC 9855 (Topology-Independent Fast Reroute using SR), RFC 8491 (MSD signalling in IS-IS), RFC 3209
and RFC 7308 (affinity semantics), RFC 8570 (IS-IS delay metrics) and RFC 4655 (PCE architecture).
It is an independent open-source project and is not affiliated with any vendor.

## Contributing

See [`CONTRIBUTING.md`](CONTRIBUTING.md). In short: `make check` must pass, new behaviour needs
tests (preferably with an independent oracle), and `make lab-configs` must leave `lab/` unchanged.

## License

[MIT](LICENSE)
