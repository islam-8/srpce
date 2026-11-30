"""Architecture fitness function: a module may only import from strictly lower layers.

The ranks mirror the layer diagram in ``docs/ARCHITECTURE.md``. Because every import must go
*down* the ranking, import cycles and upward dependencies (for example the core importing the CLI)
are impossible.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from helpers import ROOT

SRC = ROOT / "src" / "srpce"

RANK = {
    "errors": 0,
    "model": 1,
    "topology": 2,
    "spf": 2,
    "cspf": 3,
    "segments": 3,
    "disjoint": 4,
    "tilfa": 4,
    "policy": 5,
    "traffic": 6,
    "placement": 7,
    "render": 8,
    "services": 9,
    "generators": 9,
    "api": 10,
    "cli": 11,  # the CLI is the composition root: `serve` starts the API
}
#: Modules without a rank: the package root only exposes ``__version__``.
UNRANKED = {"__init__", "__main__"}


def top_level_name(path: Path) -> str:
    relative = path.relative_to(SRC)
    return relative.parts[0].removesuffix(".py")


def internal_imports(path: Path) -> set[str]:
    """Top-level ``srpce`` modules imported by ``path`` (relative imports resolved)."""
    package_depth = (
        len(path.relative_to(SRC).parts) - 1
    )  # 0 for srpce/x.py, 1 for srpce/generators/x.py
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.level > 0:
            if node.level - 1 > package_depth:
                continue
            if node.level - 1 == package_depth:
                # relative to the package root: ``from .model import X`` / ``from . import model``
                if node.module:
                    found.add(node.module.split(".")[0])
                else:
                    found.update(alias.name for alias in node.names)
            # deeper relative imports stay inside the same sub-package (generators)
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("srpce"):
            parts = node.module.split(".")
            if len(parts) > 1:
                found.add(parts[1])
    return found - {"__version__"}


MODULES = sorted(p for p in SRC.rglob("*.py") if top_level_name(p) not in UNRANKED)


def test_every_module_has_a_rank():
    assert {top_level_name(p) for p in MODULES} == set(RANK)


@pytest.mark.parametrize("path", MODULES, ids=lambda p: str(p.relative_to(SRC)))
def test_imports_only_go_down_the_layers(path: Path):
    me = top_level_name(path)
    for dependency in internal_imports(path):
        if dependency == me:
            continue  # inside a sub-package
        assert dependency in RANK, f"{me} imports unknown module {dependency}"
        assert RANK[dependency] < RANK[me], (
            f"layering violation: {me} (layer {RANK[me]}) "
            f"imports {dependency} (layer {RANK[dependency]})"
        )


def test_the_import_scanner_sees_real_dependencies():
    assert internal_imports(SRC / "services.py") >= {
        "cspf",
        "disjoint",
        "render",
        "segments",
        "spf",
    }
    assert internal_imports(SRC / "generators" / "frr.py") >= {
        "errors",
        "model",
        "policy",
        "topology",
    }
    assert internal_imports(SRC / "model.py") == {"errors"}
