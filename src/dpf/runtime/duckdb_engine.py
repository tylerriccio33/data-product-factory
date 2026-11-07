"""The DuckDB engine. `duckdb` is an optional dependency, imported only when this is created."""

from __future__ import annotations

from dpf.runtime import RuntimeUnavailableError


def duckdb_version() -> str | None:
    try:
        import duckdb
    except ImportError:
        return None
    return duckdb.__version__


class DuckDbEngine:
    name = "duckdb"
    dialect = "duckdb"

    def __init__(self) -> None:
        try:
            import duckdb
        except ImportError as exc:
            raise RuntimeUnavailableError(
                "The duckdb runtime needs the duckdb package. "
                "Install it with `uv sync --extra runtime` (or `pip install duckdb`)."
            ) from exc
        self._connection = duckdb.connect(":memory:")

    def attach(self, catalog: str) -> None:
        escaped = catalog.replace('"', '""')
        self._connection.execute(f"ATTACH IF NOT EXISTS ':memory:' AS \"{escaped}\"")

    def execute(self, sql: str) -> list[tuple]:
        cursor = self._connection.execute(sql)
        return cursor.fetchall() if cursor.description else []

    def close(self) -> None:
        self._connection.close()
