# Contributing

Thanks for helping to improve SRPCE. The project values correctness over speed of change: every
behaviour is expected to be covered by a test, preferably one that checks the engine against an
**independent** implementation.

## Setup

```bash
make venv
source .venv/bin/activate
```

or `python3 -m venv .venv && source .venv/bin/activate && pip install -e ".[dev]"`.

## Before you open a pull request

```bash
make check          # ruff lint + format check, mypy --strict, pytest with coverage (>= 90 %)
make lab-configs    # must leave `git status lab/` clean (the lab is generated from examples/)
```

`make format` applies the formatter and the auto-fixable lint rules.

If FRRouting is installed (`vtysh` on the path), the test-suite also validates every generated
router configuration with FRR's own parser, and `make frr-syntax` does the same for `lab/configs`.

## Guidelines

- **Tests.** New behaviour needs tests. Prefer property tests on seeded random topologies
  (see `tests/helpers.py`) with an independent oracle (networkx, brute force, the forwarding
  simulator) over tests that only restate the implementation. Bug fixes start with a failing test.
- **Determinism.** Output must not depend on dictionary or set iteration order. Break ties by edge
  id or name. Golden-file and lab-drift tests rely on byte-identical output.
- **Layering.** A module imports only from strictly lower layers (`tests/test_architecture.py`;
  see `docs/ARCHITECTURE.md`). Keep business logic out of `cli.py` and `api.py`; put shared use
  cases in `services.py`.
- **Types and style.** `mypy --strict` and `ruff` must pass. Public functions have docstrings that
  state their contract (arguments, errors raised).
- **Errors.** Raise the specific `SrpceError` subclass with a message that says what was wrong and
  what would be valid. Validation reports all problems at once rather than the first one.
- **Documentation.** If you change command output, regenerate the affected README block:
  `tests/test_readme.py` executes every `$ srpce ...` example and fails when it is out of date.
- **Generated files.** Never edit `lab/` or `tests/data/*.cfg` by hand. Change the generator or the
  inputs, regenerate, and review the diff.

## Adding a vendor target, a constraint or a scenario

See "Extension points" in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Reporting issues

Please include the topology/intents (or a reduced version), the exact command, the output and the
version (`srpce --version`). For path or TI-LFA discrepancies against a real router, include the
router's own view of the same prefix.
