"""Exception hierarchy used across SRPCE."""

from __future__ import annotations


class SrpceError(Exception):
    """Base class for every error raised intentionally by SRPCE."""


class TopologyError(SrpceError):
    """The topology file is malformed, inconsistent or references unknown objects."""


class ConstraintError(SrpceError):
    """A request, constraint set or input document is invalid."""


class NoPathError(SrpceError):
    """No path satisfies the requested constraints."""


class GenerationError(SrpceError):
    """Device configuration could not be generated."""
