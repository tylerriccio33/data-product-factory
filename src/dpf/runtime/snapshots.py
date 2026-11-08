"""Snapshots: the DuckDB run on fixtures must reproduce each output's committed CSV.

A snapshot is `products/<product>/snapshots/<output>.csv`: the published output as the DuckDB
runtime produces it from the fixtures. It is an "expected" target, not proof of anything on Trino.
`dpf test --update-snapshots` writes them; review the CSVs, then commit them. The comparison runs
inside the same DuckDB session as the run itself (`run_on_duckdb`), so nothing runs twice.

Format (stable by construction):
- header row of column names, then one row per output row, sorted by their text, `\\n` newlines;
- NULL is `\\N` (so it never clashes with an empty string), booleans are `true`/`false`;
- DECIMAL keeps its type scale (`12.50`); dates and timestamps are ISO (`2025-06-01 00:00:00`);
- floats use 10 significant digits (`%.10g`) so last-bit noise cannot flip a snapshot.
Time-dependent SQL must use `dpf_as_of()`; `now()` would make snapshots flaky.
"""

from __future__ import annotations

import csv
import io
from collections import Counter
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path

from dpf.codegen import Naming
from dpf.project import Project
from dpf.runtime import Engine

NULL = "\\N"
SHOWN = 3
UPDATE_COMMAND = "dpf test --update-snapshots"

Table = tuple[list[str], list[list[str]]]  # (columns, formatted rows)


def format_value(value: object) -> str:
    if value is None:
        return NULL
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return format(value, ".10g")
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date | time):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


def snapshot_path(project: Project, name: str, output: str) -> Path:
    return project.products[name].directory / "snapshots" / f"{output}.csv"


def read_outputs(engine: Engine, project: Project, name: str, env: str) -> dict[str, Table]:
    """Each published output of a product that just published, formatted and sorted."""
    naming = Naming(project.config.environments[env])
    outputs = {}
    for output in sorted(project.products[name].contract.outputs):
        relation = naming.published(name, output)
        columns = [str(r[0]) for r in engine.execute(f"DESCRIBE {relation}")]
        rows = sorted(
            [format_value(v) for v in row] for row in engine.execute(f"SELECT * FROM {relation}")
        )
        outputs[output] = (columns, rows)
    return outputs


def render(table: Table) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(table[0])
    writer.writerows(table[1])
    return out.getvalue()


def write(project: Project, name: str, outputs: dict[str, Table]) -> list[Path]:
    written = []
    for output, table in outputs.items():
        path = snapshot_path(project, name, output)
        path.parent.mkdir(exist_ok=True)
        path.write_text(render(table))
        written.append(path)
    return written


def _read(path: Path) -> Table:
    with path.open(newline="") as handle:
        rows = list(csv.reader(handle))
    return (rows[0] if rows else []), rows[1:]


def _show(rows: Counter[tuple[str, ...]]) -> str:
    shown = [",".join(r) for r in sorted(rows.elements())[:SHOWN]]
    more = sum(rows.values()) - len(shown)
    return "; ".join(shown) + (f"; +{more} more" if more > 0 else "")


def _diff(expected: Table, actual: Table) -> str:
    if expected[0] != actual[0]:
        return f"columns changed: snapshot {expected[0]}, now {actual[0]}"
    want, got = Counter(map(tuple, expected[1])), Counter(map(tuple, actual[1]))
    missing, extra = want - got, got - want
    return (
        f"{len(expected[1])} rows in the snapshot, {len(actual[1])} now. "
        f"Missing (in snapshot, not produced): {_show(missing) or 'none'}. "
        f"Extra (produced, not in snapshot): {_show(extra) or 'none'}"
    )


def compare(project: Project, name: str, outputs: dict[str, Table]) -> list[tuple[str, str, str]]:
    """(rule, message, file) for every output that is missing a snapshot or differs from it."""
    problems = []
    for output, actual in outputs.items():
        path = snapshot_path(project, name, output)
        file = path.relative_to(project.root).as_posix()
        if not path.is_file():
            problems.append(("SNAP002", f"No snapshot for output {output}: expected {file}", file))
        elif (expected := _read(path)) != actual:
            message = f"Output {output} differs from {file}: {_diff(expected, actual)}"
            problems.append(("SNAP001", message, file))
    return problems
