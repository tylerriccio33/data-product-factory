"""Derive an engine's SQL from a Trino bundle statement, refusing anything not faithful."""

from __future__ import annotations

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel, ParseError, SqlglotError, UnsupportedError

SOURCE_DIALECT = "trino"
# Iceberg physical layout: it changes how data is stored, never which rows or values result.
_LAYOUT_PROPERTIES = {"partitioning", "sorted_by", "format"}


class TranspileError(Exception):
    """The statement cannot be turned into the engine's SQL without guessing."""


def _is_layout(prop: exp.Expr) -> bool:
    if isinstance(prop, exp.FileFormatProperty):
        return True
    if isinstance(prop, exp.PartitionedByProperty):
        return True
    return isinstance(prop, exp.Property) and str(prop.name).lower() in _LAYOUT_PROPERTIES


def transpile(statement: str, dialect: str) -> tuple[str, list[str]]:
    """Return (SQL for `dialect`, notes about approximations). Raises TranspileError."""
    notes: list[str] = []
    try:
        tree = sqlglot.parse_one(statement, dialect=SOURCE_DIALECT)
    except ParseError as exc:
        raise TranspileError(f"does not parse as Trino: {exc}") from exc
    if isinstance(tree, exp.Create) and isinstance(tree.args.get("properties"), exp.Properties):
        properties: exp.Properties = tree.args["properties"]
        kept = [p for p in properties.expressions if not _is_layout(p)]
        if len(kept) != len(properties.expressions):
            notes.append("Iceberg table properties (format, partitioning, sorted_by) were dropped")
            if kept:
                properties.set("expressions", kept)
            else:
                tree.set("properties", None)
    try:
        sql = tree.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
    except UnsupportedError as exc:
        raise TranspileError(f"has no faithful {dialect} form: {str(exc).strip()}") from exc
    except SqlglotError as exc:
        raise TranspileError(f"could not be rendered for {dialect}: {exc}") from exc
    return sql, notes
