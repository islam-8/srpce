"""Shared fixtures: the example backbone, its traffic matrix and policy intents."""

from __future__ import annotations

import pytest

from helpers import EXAMPLES
from srpce.model import Topology
from srpce.policy import PolicyIntent, load_intents
from srpce.spf import FibCache
from srpce.topology import load_topology
from srpce.traffic import Demand, load_demands


@pytest.fixture(scope="session")
def topo() -> Topology:
    return load_topology(EXAMPLES / "backbone.yaml")


@pytest.fixture
def fib(topo: Topology) -> FibCache:
    return FibCache(topo)


@pytest.fixture(scope="session")
def demands(topo: Topology) -> list[Demand]:
    return load_demands(EXAMPLES / "demands.yaml", topo)


@pytest.fixture(scope="session")
def intents() -> list[PolicyIntent]:
    return load_intents(EXAMPLES / "intents.yaml")
