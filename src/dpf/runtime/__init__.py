"""A local test runtime: run a compiled Trino bundle on a small embedded engine.

The factory itself stays static. This package is an optional layer that derives a runnable form
of the bundle at run time (the bundle on disk is never changed) so contracts and checks can be
exercised against fixture data. What a pass proves is limited: see docs/RUNTIME.md.
"""

from __future__ import annotations

from typing import Protocol

from dpf.errors import FactoryError


class RuntimeUnavailableError(FactoryError):
    """The engine's package is not installed."""


class Engine(Protocol):
    """The smallest thing the runner needs from an engine."""

    name: str
    # The sqlglot dialect that bundle statements are transpiled to before `execute`.
    dialect: str

    def attach(self, catalog: str) -> None:
        """Make a (empty) catalog exist so three-part names resolve."""
        ...

    def execute(self, sql: str) -> list[tuple]:
        """Run one statement in the engine's own dialect and return all rows."""
        ...

    def close(self) -> None: ...


def create_engine(name: str) -> Engine:
    if name == "duckdb":
        from dpf.runtime.duckdb_engine import DuckDbEngine

        return DuckDbEngine()
    raise FactoryError(f"Unknown runtime engine {name!r}; available: duckdb")
