# Algorithms

This document defines the algorithms behind SRPCE, argues why they are correct, and states where
they are heuristic.

Contents: [1 Model](#1-model-and-notation) · [2 SPF and ECMP DAGs](#2-spf-and-ecmp-dags) ·
[3 Constrained paths](#3-constrained-paths) · [4 Disjoint pairs](#4-optimal-disjoint-pairs) ·
[5 Segment lists](#5-segment-lists) · [6 Forwarding simulator](#6-forwarding-simulator) ·
[7 TI-LFA](#7-ti-lfa) · [8 Capacity model](#8-capacity-model-and-failure-what-if) ·
[9 Placement](#9-placement) · [10 Determinism](#10-determinism-rules) ·
[11 Complexity](#11-complexity-summary)

## 1 Model and notation

- The network is a directed multigraph *G = (V, E)*. A physical link yields two directed edges;
  parallel links yield parallel edges. Every edge *e* has strictly positive integer costs
  `igp(e)`, `te(e)`, `delay(e)`, a capacity, a set of affinities and a set of SRLG ids. The loader
  enforces strict positivity, which guarantees that shortest-path DAGs are acyclic.
- A **failure** *F = (L, N)* removes the links *L* (both directions) and the nodes *N* (with all
  their edges). *G − F* is the surviving graph.
- *dist_F(s, t)* is the shortest IGP distance in *G − F*. *DAG_F(s, t)* is the set of edges that lie
  on **at least one** shortest *s → t* path in *G − F*. Without a subscript, *F* is empty.
- **IGP forwarding model.** A router *u* forwards traffic towards *t* over the edges of
  *DAG(u, t)* that leave *u* (ECMP), splitting equally per next-hop edge. "Pre-failure FIB" means
  tables computed on *G*; "converged FIB" means tables computed on *G − F*.

## 2 SPF and ECMP DAGs

`spf.spf` is Dijkstra's algorithm that, instead of one parent per node, keeps **every** parent edge
that attains the minimum distance. With strictly positive costs, all parents of a node are settled
before the node itself, so the structure is complete and acyclic.

From the resulting `SpfTree`:

- `dag(t)`: traverse parent edges backwards from *t*. The visited edges are exactly *DAG(s, t)*:
  an edge belongs to the set iff it enters a node that is on a shortest path to *t*, and every
  parent edge of such a node is itself on a shortest path to *t*.
- `first_hops(t)`: edges of `dag(t)` leaving the source: the ECMP next hops.
- `path_count(t)`: dynamic programme over nodes sorted by distance: `count(v) = Σ count(src(e))`
  over parent edges.
- `iter_paths(t)`: depth-first enumeration of the DAG in lexicographic edge-id order; bounded by a
  limit because the number of equal-cost paths can be exponential.

`FibCache` memoises trees per `(source, metric, failure)`. Complexity: *O(E log V)* per tree.

## 3 Constrained paths

**Edge-level constraints** are decomposable: they remove edges before SPF runs (`make_edge_filter`).

| Constraint | An edge is kept iff |
|---|---|
| `exclude_nodes`, `exclude_links` | neither endpoint / link id is listed |
| `exclude_srlgs` | it carries none of the listed SRLGs |
| `exclude_any` | it carries none of the listed affinities |
| `include_any` | it carries at least one listed affinity |
| `include_all` | it carries all listed affinities |
| `bandwidth_mbps` | the residual capacity is at least the requested bandwidth |

The affinity trio follows the RSVP-TE semantics of RFC 3209. Residual capacity comes from an
optional per-edge map, which is how bandwidth admission and placement account for earlier
reservations.

**Path-level constraints** (`max_hops`, `max_delay_us`, `max_cost`) are not decomposable, and
shortest path under multiple additive constraints is NP-hard. SRPCE therefore uses the standard
practical approach: enumerate paths in non-decreasing cost with Yen's algorithm and return the first
that satisfies them. Enumeration stops early when the cost alone already violates a bound (cost
is non-decreasing) and after `k_limit` candidates otherwise. The search is exact up to `k_limit`;
when it ends because of the limit, the error message says how many candidates were examined (raise
it with `srpce path --k N`).

**Waypoints** (`via`) chain shortest legs `src → w1 → ... → dst`. For each leg the nodes already
used, and the waypoints still to come, are blocked, so the concatenation is loop-free and visits
the waypoints in the requested order. This is a heuristic: a feasible waypoint path that requires a
non-shortest leg is not found.

### Yen's algorithm (`k_shortest_paths`)

Yen enumerates *loop-free* paths in non-decreasing cost. For each accepted path and each prefix
(*root*), a *spur* path is computed from the prefix end after removing (a) every edge that extends
an already-accepted path with the same root and (b) all root nodes except the spur node. Candidates
are deduplicated by their edge-id tuple and kept in a heap keyed by `(cost, edge ids)`, which also
makes tie-breaking deterministic. Paths are *edge* sequences, so parallel links yield distinct
paths. The test-suite checks the enumeration against networkx's `shortest_simple_paths` (costs) and
against exhaustive DFS (every simple path exactly once).

## 4 Optimal disjoint pairs

Two paths between the same endpoints are

- **link-disjoint** if they share no link (either direction),
- **node-disjoint** if additionally they share no transit node,
- **SRLG-disjoint** if additionally no link of one shares an SRLG with a link of the other.

**Why not "delete the shortest path and search again"?** On *trap topologies* the shortest path
separates source and destination once removed, even though a disjoint pair exists (the classic
example is in `tests/test_disjoint.py`). Suurballe/Bhandari solve the plain link-disjoint case, but
SRLG-disjointness is NP-hard in general and constraints (affinity, bandwidth, delay budgets) break
the flow formulation, so SRPCE uses an exact search with a proven stopping rule.

**Algorithm** (`compute_disjoint_pair`): enumerate candidate primaries *P* in non-decreasing cost
with Yen. For each feasible *P*, remove everything that shares risk with *P* (its links, plus its
transit nodes in node mode, plus all links in any SRLG that *P* touches in SRLG mode), and find the
cheapest feasible secondary *S(P)*. Keep the pair with the smallest total, breaking ties by primary
cost and edge ids.

**Stopping rule and optimality.** Let *{A, B}* be an optimal pair with cost(A) ≤ cost(B). *A* is
enumerated as a primary, and *S(A)* costs at most cost(B), so a pair at least as good is found when
*A* is processed. A later primary *P* with cost(P) ≥ best/2 can only be the cheaper member of a pair
whose total is ≥ 2·cost(P) ≥ best, so it cannot improve the result. The search therefore stops as
soon as `2 · cost(P) ≥ best` and the result is exactly optimal (`optimal=True`). If the candidate cap
(`max_candidates`, default 64) is reached first, the best pair found so far is returned with
`optimal=False`. Tests compare the result with brute-force enumeration over all simple-path pairs
for all three modes.

## 5 Segment lists

### 5.1 Semantics

- A **node segment** for *t* is forwarded by every router along all shortest paths to *t* and is
  consumed at *t*. It is valid for a desired sub-path only if the network would send the traffic
  along that sub-path.
- An **adjacency segment** is local to one router and forces one specific outgoing edge. It is
  always applicable at the router that owns it.
- After a node segment ends at *t*, the next label is processed at *t*; after an adjacency segment
  the next label is processed at the far end of that edge.

### 5.2 Validity of a node segment

Let *P* be the desired sub-path from *s* to *t* (a slice of the path being encoded). Using the
pre-failure IGP tables:

- **EXACT mode:** *P* is the *only* shortest path: `igp(P) = dist(s, t)` **and** the edges of
  `DAG(s, t)` are exactly the edges of *P* (so no ECMP branch deviates).
- **ECMP-SAFE mode:** `igp(P) = dist(s, t)` and *every* edge of `DAG(s, t)` satisfies the
  acceptance predicate (traffic may spray over all equal-cost branches, all of which are
  acceptable). With the trivial predicate this collapses `pe1 -> pe2` to one label.

### 5.3 The encoder is greedy and minimal

`encode_path` starts at the head-end and repeatedly takes the **farthest** node of the path that a
node segment can validly reach; if even the next node cannot be reached, it uses the adjacency
segment of the next edge.

*Lemma (closure).* If a node segment *s → t* is valid for sub-path *P*, then (a) for every node *t'*
on *P* the segment *s → t'* is valid, and (b) for every node *s'* on *P* the segment *s' → t* is valid.
In EXACT mode both follow from the sub-path property of shortest paths and uniqueness (a second
shortest *s → t'* path would yield a second shortest *s → t* path by concatenation). In ECMP-SAFE
mode, if *t'* lies on the shortest path *P*, then any shortest *s → t'* path extends with
*P[t'..t]* to a shortest *s → t* path, hence `DAG(s, t') ⊆ DAG(s, t)`; the argument for (b) is
symmetric.

*Consequence.* Let *R(i)* be the farthest index reachable from position *i* with one segment
(at least *i + 1* thanks to adjacency segments). By (b), *R* is non-decreasing along a segment, so
the standard greedy-exchange argument for covering a line with intervals shows that taking the
farthest reach at every step uses the minimum number of segments. The test-suite verifies this
against an independent dynamic programme (using networkx to decide node-segment validity) on 40
random topologies. Cost: *O(n²)* validity checks for an *n*-hop path, each a cache hit after the
first SPF from that node.

### 5.4 MSD

`Node.msd` is the number of labels the router can impose (RFC 8491 signals it in IS-IS). Policies
expose their depth (`SrPolicy.max_depth`) and TI-LFA compares each repair with the PLR's MSD.

## 6 Forwarding simulator

`simulate_forwarding(head_end, segments, fib_failure, down)` replays a SID list hop by hop and
returns **every** forwarding path. Its state is a set of `(current node, edges so far)` pairs. A
node segment branches over all ECMP paths towards its end node; an adjacency segment advances along
its edge (and is dropped if the packet is not at the owning router).

Two failure views are kept apart deliberately:

- `fib_failure` selects the topology on which routing tables were computed: `None` is the
  pre-failure FIB, a failure models the *converged* FIB.
- `down` lists elements that are physically dead: forwarding onto one drops the packet.

TI-LFA validation uses `fib_failure = None, down = F` (the network has not converged, but the
failure has happened). Post-convergence analysis uses `fib_failure = F, down = F`.

The simulator shares no logic with the encoder: it only follows tables. That independence is what
makes `verify_encoding` meaningful.

## 7 TI-LFA

### 7.1 Setting

A *point of local repair* (PLR) *S* protects the outgoing edge *e = (S → E)* for every destination
*D* whose primary shortest path leaves *S* over *e*. The protected element is

| Mode | Failure set *F* |
|---|---|
| `link` | the link of *e* (both directions) |
| `node` | the neighbour *E*; if *D = E* it degrades to `link`, since a failed destination cannot be reached |
| `srlg` | every link sharing an SRLG with the link of *e*; without SRLG it degrades to `link` |

### 7.2 Step 1: ECMP protection

If *S* has a primary next hop *f ≠ e* that is not blocked by *F* and whose whole downstream part of
`DAG(S, D)` avoids *F*, the destination is already protected by an equal-cost alternative and
needs no repair list (`status = ecmp`). The downstream check matters: with node or SRLG protection
an alternative next hop may still lead into the failed element further along.

### 7.3 Step 2: follow the post-convergence path

Otherwise compute the shortest paths from *S* to *D* in *G − F*: these are where traffic will go
once the IGP converges. Repairing along them avoids transient detours and micro-loops. If *D* is
unreachable in *G − F* the destination is `unprotected` (a partition; no repair can exist).
Up to `max_postconv_paths` (default 8) equal-cost candidates are encoded and the one with the
fewest labels (then lexicographically smallest) is chosen.

### 7.4 Step 3: encode the path so it is safe *before* convergence

The post-convergence path *P\** is encoded with the ECMP-SAFE encoder and the predicate
"edge ∉ *F*", **evaluated against the pre-failure DAGs**, because during the repair window every
router except the PLR still forwards on its old tables. A trailing node segment of *D* is dropped:
the packet already carries *D*'s node SID beneath the repair list.

*Safety theorem.* Take an accepted node segment *s → t* of the repair. Then
`igp(P*[s..t]) = dist(s, t)` and every edge of the pre-failure `DAG(s, t)` survives *F*. Every
pre-failure shortest *s → t* path *Q* therefore exists in *G − F*, so `dist_F(s, t) = dist(s, t)`,
and *Q* is also a shortest path in *G − F*. Replacing *P\*[s..t]* in *P\** by any such *Q* keeps the
total cost, so every branch the network can take is again a post-convergence shortest path from *S*
to *D*. Adjacency segments are single edges of *P\**, which survive by construction. Hence:
nothing is dropped, nothing crosses *F*, and every branch has cost `dist_F(S, D)`.
`repair_forwards_safely` re-proves this *by simulation* for every entry, and the tests apply it to
thousands of entries on random topologies.

*Completeness.* Adjacency segments make every single edge of *P\** encodable, so the encoder never
fails: a destination is `unprotected` **if and only if** *F* partitions *S* from *D* (checked against
networkx connectivity in the tests). This is the "topology-independent" claim of TI-LFA.

### 7.5 Relation to RFC 9855 (P-space, Q-space) and repair shapes

RFC 9855 describes the repair in terms of the *P-space* (nodes reachable from the PLR without any
shortest path crossing the protected element), the *Q-space* (nodes that reach *D* without
crossing it) and PQ nodes, and explicitly lets implementations choose their own algorithm for the
segment list. The validity test of the encoder corresponds to those sets: for the first segment
from *S* it says "no pre-failure shortest path from *S* to *t* crosses *F*" (P-space membership of
*t*), and for the segment that ends at *D* it says the same from the segment start (Q-space
membership). Adjacency segments realise the *extended* P-space and bridge P to Q when they are not
adjacent. The shape of the repair list (without the terminal node SID of *D*) is reported using the
RFC's vocabulary:

| Shape | Repair list | Meaning |
|---|---|---|
| `ecmp` | (none) | an equal-cost alternative already protects the destination |
| `pq-node` | node | a PQ node exists: one node SID |
| `adjacency` | adjacency | the backup starts with an adjacency to a node that is already in Q-space |
| `p+q-adjacent` | node, adjacency | P and Q are directly connected by one link |
| `adjacency+pq` | adjacency, node | extended P-space: one hop to a neighbour, then a PQ node |
| `distant-pq` | node, node | P and Q are not adjacent; two node SIDs bridge them |
| `multi-segment` | anything longer | three or more segments |

SRPCE does not compute the P/Q sets explicitly; it derives the repair from the post-convergence
path. A router vendor may pick among equal-cost post-convergence paths differently, which changes
labels but not the behaviour.

### 7.6 MSD check

`CoverageReport.msd_violations` lists repairs whose label count exceeds the PLR's `msd`. The count is
the number of labels the PLR must *impose* (the repair list); labels already in the packet are
carried over.

## 8 Capacity model and failure what-if

**ECMP flow propagation** (`ecmp_loads`). Given the source's SPF tree and a destination, take
`DAG(s, t)`, order its nodes by distance (a topological order because metrics are positive), push
the whole volume into the source, and at every node split the inflow equally over its outgoing DAG
edges. Parallel links are separate next hops. The loads obey conservation at every transit node
(tested), and the volume leaving the source equals the volume entering the destination.

**Policy steering.** A demand steered into an SR policy follows the segment list of the highest-
preference candidate that is *valid* in the state being analysed: a node segment is routed with ECMP
over the (possibly converged) tables, an adjacency segment loads one edge. After a failure the
tables are the converged ones, so a node segment whose old path died simply follows the new IGP
path (and may split), while an adjacency segment over a dead link, or a node segment towards a dead
node, invalidates its candidate. If every candidate is invalid the demand **falls back to the IGP**,
mirroring a coloured service route whose SR policy went down.

**Scenarios.** Every link, every node and every SRLG with at least two member links (a single-link
SRLG duplicates the link scenario). Demands whose source or destination is the failed node are
*excluded*; demands that become unreachable are *unroutable* and count as violations.

**Utilisation and ranking.** Utilisation is load divided by the capacity of the directed edge.
Scenarios and links are ranked with a rounding-based key (`traffic.rank_key`) so floating-point
noise never decides a tie.

**Limitations.** Static demands, equal ECMP splitting, no queueing or microbursts, single failures
only. Transient loads during the fast-reroute window are not modelled; only converged states are.

## 9 Placement

`place_demands` starts from plain IGP routing and repeats:

1. find links above the target; take the most utilised;
2. among the not-yet-steered demands that contribute traffic to it, take the largest;
3. remove that demand's load and find the cheapest path whose every edge has at least the demand's
   volume of **headroom** (`capacity × target − remaining load`), using CSPF with that residual map;
4. if one exists, move the demand onto it (one SR policy with an exact segment list and an IGP
   fallback candidate); otherwise try the next contributor, and finally mark the link unresolved.

*Termination.* Every pass either stops or steers one more demand and steered demands are never
reconsidered, so there are at most *|demands| + 1* passes.

*Monotonicity.* A move only places load on edges that, by construction, stay at or below the target
after the move, and only removes load elsewhere. Hence the set of overloaded edges never grows and
the maximum utilisation never increases (both asserted in the tests).

It is a heuristic: it does not look ahead, and it can leave a link overloaded when an optimal
multi-commodity-flow solution would not. Such links are reported, not hidden.

## 10 Determinism rules

- Adjacency is sorted by `(destination, edge id)`; SPF parents are sorted by edge id; Dijkstra's
  heap breaks ties by node name.
- Path enumeration is lexicographic in edge ids; Yen's candidate heap is keyed by
  `(cost, edge ids)`.
- Ties between equally good results (disjoint pairs, post-convergence candidates, placement
  contributors) are broken by cost, then edge ids or names.
- Utilisation ranking rounds to nine digits before comparing.
- Auto-allocated adjacency SIDs, binding SIDs and policy colours follow sorted order.
- Generated files contain no timestamps.

## 11 Complexity summary

*V* nodes, *E* directed edges, *n* path length, *K* candidate paths, *D* demands.

| Operation | Cost |
|---|---|
| SPF with ECMP DAG | *O(E log V)* |
| ECMP DAG of one destination | *O(E)* |
| Yen's algorithm, *K* paths | *O(K · n · E log V)* |
| Disjoint pair | *O(C · (Yen step + secondary search))* with *C* ≤ `max_candidates` |
| Encode an *n*-hop path | *O(n²)* validity checks (cache hits after the first SPF per node) |
| TI-LFA (whole network) | *O(E · V)* (PLR, link, destination) entries, one SPF per (PLR, failure) |
| One what-if scenario | *O(V)* SPF trees plus *O(D · E)* flow propagation |
| Placement | at most *D + 1* passes, each a CSPF per candidate demand |
