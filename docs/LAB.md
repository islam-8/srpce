# The lab: containerlab + FRRouting

The lab turns the example network into eight FRRouting routers, using nothing but files that SRPCE
generated from `examples/backbone.yaml` and `examples/intents.yaml`. It lets you check, on a real
routing stack, the things SRPCE predicts: IS-IS adjacencies, SR labels, TI-LFA backups and SR-TE
policies.

> **Status.** The generated configuration is validated with FRR's own CLI parser (`vtysh
> --dryrun`, FRR 8.4.4) by the test-suite and by CI. The containerlab *runtime* (booting the
> containers and running `make lab-verify`) was **not executed** in the environment where this
> repository was produced, because it had no Docker. If something in the lab misbehaves, please
> treat it as a lab-bring-up issue first and compare against the troubleshooting section below.

## What is in `lab/`

```text
lab/
|-- srpce-lab.clab.yml          containerlab topology (generated)
|-- scripts/verify.sh           health check for the running lab (generated)
`-- configs/<router>/           one directory per router (generated)
    |-- frr.conf                IS-IS + SR-MPLS + TI-LFA, static adjacency SIDs, SR-TE policies
    |-- daemons                 enables zebra, isisd and pathd
    `-- vtysh.conf              integrated configuration mode
```

Everything under `lab/` is generated: `make lab-configs` regenerates it, the test-suite fails if
the committed files differ from what the generator produces, and CI runs the same check. Do not
edit the files by hand; change `examples/*.yaml` and regenerate.

## What the generated configuration does

Per router (`frr.conf`):

- **IS-IS, level 2 only**, point-to-point `/31` links, wide metrics, one adjacency per link, the
  IGP metric from `igp_metric`. The NET is `49.0001.<system-id>.00` with the system ID derived
  from the router-id (`10.0.0.11` becomes `0100.0000.0011`), which makes system IDs unique.
- **Segment Routing (MPLS)**: the global block from the topology (`16000-23999`), the node SID as
  `segment-routing prefix <loopback>/32 index <sid_index>`, and the node's MSD.
- **TI-LFA** on every interface (`isis fast-reroute ti-lfa`; `--node-protection` adds node
  protection).
- **Static adjacency-SID cross-connects** (`mpls lsp <label> <neighbour> implicit-null`). FRR's
  IS-IS allocates adjacency SIDs dynamically (it offers no command to choose their values in the
  versions this project targets), but the SID lists computed by SRPCE name adjacency labels from
  `topology.yaml`. Programming matching static pop-and-forward entries makes those labels valid on
  the wire.
- **SR-TE policies** (`segment-routing / traffic-eng`) at their head-ends: one `segment-list` per
  candidate path with `index N mpls label L` entries, and a `policy color C endpoint X` with
  `binding-sid` and one `candidate-path preference P name N explicit segment-list ...` per
  candidate.

The containerlab file adds, per container, the kernel settings MPLS needs
(`net.ipv4.ip_forward`, `net.mpls.platform_labels` and `net.mpls.conf.<interface>.input=1`).

## Prerequisites

- A **Linux** host (a VM is fine) with Docker and [containerlab](https://containerlab.dev).
  Docker Desktop on macOS or Windows does not provide the kernel MPLS support the lab needs; use a
  Linux VM there.
- The MPLS kernel modules on the host: `sudo modprobe mpls_router mpls_iptunnel`.
- Network access to pull the FRR image (`quay.io/frrouting/frr:10.3.1` by default).

## Bring-up and verification

```bash
make lab-up         # modprobe, then: cd lab && sudo containerlab deploy -t srpce-lab.clab.yml
make lab-verify     # bash lab/scripts/verify.sh
make lab-down       # sudo containerlab destroy -t srpce-lab.clab.yml --cleanup
```

IS-IS adjacencies form within a few seconds (hello interval 1 s, multiplier 3). `verify.sh` then
checks, via `docker exec ... vtysh -c ...`:

1. each router has all of its IS-IS adjacencies **Up** (the expected count comes from the topology);
2. each router's MPLS label table contains the node SID label of every *other* router;
3. each head-end shows its SR-TE policies.

Every check prints `ok` or `FAIL`, and the script ends with `lab verification passed` or exits with
status 1. Override the lab name with `LAB=<name>`.

## Looking around

Open a shell on any router (container names are `clab-<lab>-<router>`):

```bash
docker exec -it clab-srpce-lab-pe1 vtysh
```

Useful commands (exact output varies with the FRR version):

| Command | What to look for |
|---|---|
| `show isis neighbor` | one `Up` adjacency per link |
| `show isis route` | the loopbacks of all routers; with TI-LFA enabled, recent FRR versions also list the computed backup paths |
| `show isis segment-routing node` | the node SIDs learned for the domain |
| `show mpls table` | installed labels: node SIDs (`16001`...), the static adjacency labels (`24000`...) |
| `show sr-te policy` | the policies from `srpce compile`, with their candidate paths and segment lists |
| `show running-config` | the configuration as loaded |

## Experiments: compare the lab with SRPCE

1. **Labels.** `srpce path -t examples/backbone.yaml pe1 pe3 --exclude-link L02` predicts the SID
   list `[24002, 16003]`. On `pe1`, `show mpls table` shows label `24002` (a static cross-connect
   towards `p2` over `eth3`) and `16003` (the node SID of `pe3`).
2. **Policies.** `srpce compile -t examples/backbone.yaml -i examples/intents.yaml` lists every
   policy with its labels; `show sr-te policy` on `pe1`, `pe2` and `pe3` should show the same
   segment lists and binding SIDs (30000 and up).
3. **TI-LFA backups.** `srpce tilfa -t examples/backbone.yaml --plr pe1 --dst pe3` predicts that
   the backup for `L02` is the parallel circuit `L12` through adjacency SID `24002`. Compare with
   the backup FRR reports for `10.0.0.3/32` on `pe1` in `show isis route`. With
   `--protection srlg` SRPCE predicts a repair via `p1` instead, because `L12` shares a duct with
   `L02`. A vendor implementation may pick among equal-cost post-convergence paths differently,
   so compare the *behaviour* (post-convergence path, loop freedom) as well as the labels.
4. **Failure and reconvergence.** Take a link down and watch the network reconverge:

   ```bash
   docker exec clab-srpce-lab-p2 ip link set eth3 down     # fails L04 (p2 - pe3)
   docker exec clab-srpce-lab-pe1 vtysh -c 'show isis route'
   docker exec clab-srpce-lab-p2 ip link set eth3 up
   ```

   Compare the new paths with `srpce path` after removing the link, and the utilisation shift with
   `srpce simulate -t examples/backbone.yaml -d examples/demands.yaml --scenarios link`.

The Linux kernel has no fast-reroute primitive, so do not expect to *measure* a 50 ms switchover
in this lab. Its value is the control plane: adjacencies, SR labels, the backups FRR computes,
policy installation and post-convergence paths.

## Changing things

| I want to... | Do this |
|---|---|
| change the network or the policies | edit `examples/backbone.yaml` / `examples/intents.yaml`, run `make lab-configs`, then `containerlab redeploy` |
| use another FRR image | `srpce underlay ... --image quay.io/frrouting/frr:<tag>` (use FRR 8.4 or newer; the syntax was validated against the 8.4.4 parser) |
| rename the lab | `srpce underlay ... --lab-name <name>` and run `LAB=<name> ./lab/scripts/verify.sh` |
| enable node protection | `srpce underlay ... --node-protection` |
| turn TI-LFA off | `srpce underlay ... --no-ti-lfa` |

## Troubleshooting

- **`show mpls table` is empty or labels are missing.** Check that the host has the modules
  (`lsmod | grep mpls`) and that the container has MPLS enabled:
  `docker exec clab-srpce-lab-pe1 sysctl net.mpls.platform_labels` should print `100000`.
- **Adjacencies stay down.** Check the interface list in `show interface brief` against
  `srpce show -t examples/backbone.yaml`, and that Docker created `eth1`... `ethN` in the order
  the links are listed in `srpce-lab.clab.yml`.
- **A policy is missing from `show sr-te policy`.** The head-end must run `pathd`
  (`daemons` has `pathd=yes`) and the configuration must have loaded: `show running-config | include
  traffic-eng`.
- **`make lab-verify` reports FAIL right after deploy.** IS-IS needs a few seconds; run it again.

## What the lab does not do

It does not steer traffic into the SR-TE policies (that needs BGP colour or static routes, which are
site-specific), and no hosts are attached, so there is no end-to-end user traffic. Each policy's
binding SID (30000 and up) is its entry point if you want to send labelled traffic into a policy
manually.
