"""Fixture data for source tables.

Convention: one CSV file per source table at `<fixtures_dir>/<catalog>/<table>.csv`, relative to
the project root (default `fixtures/core/customers.csv`). Sources are shared between products, so
fixtures live with the catalogs, not with a product. The header row names catalog columns; any
column left out is NULL; an empty cell is NULL (use a single space for a blank string). Values are
cast to the catalog's declared column type, and NULL in a column the catalog declares NOT NULL is
a fixture error.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

from dpf.codegen import literal, quote
from dpf.hashing import digest, hash_file
from dpf.models import SourceTable
from dpf.project import Project


class FixtureError(Exception):
    pass


@dataclass(frozen=True)
class Fixture:
    ref: str
    path: Path
    table: SourceTable
    rows: list[dict[str, str | None]]


def fixture_path(project: Project, ref: str) -> Path:
    catalog, _, table = ref.partition(".")
    return project.root / project.config.fixtures_dir / catalog / f"{table}.csv"


def fixtures_hash(project: Project, refs: list[str]) -> str:
    """Identity of the fixture files a run depends on. A missing file is part of the identity."""
    paths = {ref: fixture_path(project, ref) for ref in sorted(refs)}
    return digest({ref: hash_file(p) if p.is_file() else None for ref, p in paths.items()})


def load_fixture(project: Project, ref: str, table: SourceTable) -> Fixture:
    path = fixture_path(project, ref)
    with path.open(newline="") as handle:
        reader = csv.DictReader(handle)
        header = reader.fieldnames or []
        known = {c.name for c in table.columns}
        unknown = [name for name in header if name not in known]
        if unknown:
            raise FixtureError(f"{path.name}: columns not in the catalog for {ref}: {unknown}")
        if len(set(header)) != len(header):
            raise FixtureError(f"{path.name}: duplicate column in the header")
        rows: list[dict[str, str | None]] = []
        for number, raw in enumerate(reader, start=2):
            if None in raw or any(v is None for v in raw.values()):
                raise FixtureError(f"{path.name}:{number}: row has the wrong number of cells")
            row = {name: (value if value != "" else None) for name, value in raw.items()}
            for column in table.columns:
                if not column.nullable and row.get(column.name) is None:
                    raise FixtureError(
                        f"{path.name}:{number}: {column.name} is NOT NULL in the catalog for {ref}"
                    )
            rows.append(row)
    return Fixture(ref, path, table, rows)


def _value(value: str | None, type_: str) -> str:
    if value is None:
        return "NULL"
    if type_.upper() in {"VARCHAR", "TEXT", "STRING"}:
        return literal(value)
    return f"CAST({literal(value)} AS {type_})"


def fixture_statements(fixture: Fixture, parts: tuple[str, str, str]) -> list[str]:
    """Trino-dialect DDL and inserts for one fixture, so they go through the same transpiler."""
    catalog, schema, _name = parts
    target = ".".join(quote(p) for p in parts)
    columns = fixture.table.columns
    definitions = ",\n".join(
        f"  {quote(c.name)} {c.type}{'' if c.nullable else ' NOT NULL'}" for c in columns
    )
    statements = [
        f"CREATE SCHEMA IF NOT EXISTS {quote(catalog)}.{quote(schema)}",
        f"CREATE OR REPLACE TABLE {target} (\n{definitions}\n)",
    ]
    if fixture.rows:
        names = ", ".join(quote(c.name) for c in columns)
        values = ",\n".join(
            "  (" + ", ".join(_value(row.get(c.name), c.type) for c in columns) + ")"
            for row in fixture.rows
        )
        statements.append(f"INSERT INTO {target} ({names}) VALUES\n{values}")
    return statements
