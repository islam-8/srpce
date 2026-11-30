# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project follows
[Semantic Versioning](https://semver.org/).

## [1.0.0]

### Added

- Topology model and loader with exhaustive, aggregated validation (YAML/JSON).
- SPF with full ECMP shortest-path DAGs and a failure-aware FIB cache.
- Constrained path computation (metric, bandwidth, affinities, SRLG/link/node exclusion, waypoints,
  hop, delay and cost limits) with Yen's K-shortest-paths.
- Optimal link-, node- and SRLG-disjoint path pairs with a proven stopping rule.
- ECMP-aware segment-list encoder (exact and ECMP-safe modes) and an independent forwarding
  simulator that verifies every segment list.
- TI-LFA analysis for link, node and SRLG protection with MSD checks and repair-shape
  classification.
- Failure what-if analysis (link, node, SRLG) with SR-policy steering and IGP fallback.
- Bandwidth-aware placement of SR policies.
- SR policy intents with sequential bandwidth admission, candidate paths and binding SIDs.
- FRRouting (IS-IS, SR-MPLS, TI-LFA, `pathd`) and Cisco IOS-XR SR-TE policy generators.
- containerlab topology and verification script generation; a committed reference lab.
- Command-line interface with exit-code gates for CI, and a REST API with OpenAPI documentation.
- Dockerfile, docker-compose file, Makefile and GitHub Actions workflow.
- Test-suite with property tests against independent oracles, golden files, FRR parser validation,
  executed README examples and an architecture-layering test.
