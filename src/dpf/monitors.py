"""SLA monitors generated from the contract: ready-to-run Trino SQL plus a tool-neutral manifest.

Nothing here runs anything. `monitors.sql` holds one query per monitor and `monitors.json` lists
them with the metadata any scheduler or alerter needs. Every query returns exactly one row with
`last_at`, `observed_age_seconds`, `threshold_seconds`, and `breached`. An alert is a row with
`breached = true`. A table that has never been written to is a breach.

Freshness comes from Iceberg metadata where the data model has no usable timestamp: a build moves
the `"<table>$snapshots"` metadata table's `committed_at`, so no column has to be added to the
output. Streams are measured by their declared event time instead. The queries use the cluster
clock (`current_timestamp`), not `dpf_as_of()`: a monitor judges the world as it is now.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from dpf.codegen import CompiledProduct, quote
from dpf.project import Product, Project

if TYPE_CHECKING:
    from dpf.plugins import ArtifactContext

MONITORS_JSON = "monitors.json"
MONITORS_SQL = "monitors.sql"
MONITOR_MARKER = "-- @monitor "
SNAPSHOTS_SUFFIX = "$snapshots"
METRIC = "observed_age_seconds"


def product_monitor_id(product: str, output: str) -> str:
    return f"{product}.{output}.freshness"


def source_monitor_id(product: str, ref: str) -> str:
    return f"{product}.source.{ref}.freshness"


def expected_monitor_ids(project: Project, product: Product) -> list[str]:
    """The monitors a contract and its inputs call for. `codegen.verify` compares against these."""
    ids = [product_monitor_id(product.name, output) for output in sorted(product.contract.outputs)]
    for ref in sorted(product.spec.consumes.sources):
        table = project.source_table(ref)
        if table is not None and table.freshness_sla is not None:
            ids.append(source_monitor_id(product.name, ref))
    return ids


def _query(relation: str, timestamp: str, now: str, threshold: int) -> str:
    age = f"date_diff('second', last_at, {now})"
    return (
        f"WITH latest AS (SELECT max({timestamp}) AS last_at FROM {relation})\n"
        f"SELECT last_at, {age} AS {METRIC}, {threshold} AS threshold_seconds, "
        f"coalesce({age} > {threshold}, true) AS breached\n"
        "FROM latest"
    )


def _snapshots(parts: tuple[str, str, str]) -> str:
    catalog, schema, table = parts
    return ".".join(quote(p) for p in (catalog, schema, f"{table}{SNAPSHOTS_SUFFIX}"))


def _monitor(
    id_: str,
    kind: str,
    product: Product,
    output: str | None,
    source: str | None,
    description: str,
    query: str,
    threshold: int,
    severity: str,
    every_seconds: int,
) -> dict[str, Any]:
    return {
        "id": id_,
        "kind": kind,
        "product": product.name,
        "output": output,
        "source": source,
        "description": description,
        "query": query,
        "breach_column": "breached",
        "threshold": {"metric": METRIC, "operator": ">", "seconds": threshold},
        "severity": severity,
        "owner": product.spec.owner,
        "schedule": {"every_seconds": every_seconds},
    }


def build_monitors(project: Project, compiled: CompiledProduct) -> list[dict[str, Any]]:
    product = compiled.product
    naming = compiled.naming
    sla = product.contract.sla
    build_every = int(sla.schedule.total_seconds())
    now = "current_timestamp"
    monitors: list[dict[str, Any]] = []
    budget = int(sla.freshness.total_seconds())
    for output in sorted(product.contract.outputs):
        relation = _snapshots(naming.published_parts(product.name, output))
        monitors.append(
            _monitor(
                product_monitor_id(product.name, output),
                "product_freshness",
                product,
                output,
                None,
                f"{product.name}.{output} was last built within its {budget}s freshness SLA",
                _query(relation, "committed_at", now, budget),
                budget,
                "critical",
                build_every,
            )
        )
    for ref in sorted(product.spec.consumes.sources):
        table = project.source_table(ref)
        if table is None or table.freshness_sla is None:
            continue
        threshold = int(table.freshness_sla.total_seconds())
        every = min(build_every, threshold)
        parts = naming.source_parts(table.physical)
        if table.stream is not None:
            threshold += int(table.stream.allowed_lateness.total_seconds())
            relation = ".".join(quote(p) for p in parts)
            query = _query(
                relation,
                quote(table.stream.event_time),
                "CAST(current_timestamp AS TIMESTAMP(6))",
                threshold,
            )
            how = f"newest {table.stream.event_time}, allowing {table.stream.allowed_lateness}"
        else:
            query = _query(_snapshots(parts), "committed_at", now, threshold)
            how = "last snapshot commit"
        monitors.append(
            _monitor(
                source_monitor_id(product.name, ref),
                "source_freshness",
                product,
                None,
                ref,
                f"Source {ref} is within its {int(table.freshness_sla.total_seconds())}s "
                f"freshness SLA ({how}), which {product.name} depends on",
                query,
                threshold,
                "warning",
                every,
            )
        )
    return monitors


def render_monitors(project: Project, compiled: CompiledProduct) -> dict[str, str]:
    product = compiled.product
    monitors = build_monitors(project, compiled)
    document = {
        "product": product.name,
        "version": product.spec.version,
        "env": compiled.env,
        "monitors": monitors,
    }
    lines = [
        f"-- GENERATED by dpf monitors for {product.name} v{product.spec.version} "
        f"env={compiled.env}\n",
        "-- Each query returns one row; alert when `breached` is true.\n\n",
    ]
    for monitor in monitors:
        header = {k: v for k, v in monitor.items() if k not in {"query", "description"}}
        lines.append(f"{MONITOR_MARKER}{json.dumps(header, sort_keys=True)}\n")
        lines.append(f"-- {monitor['description']}\n{monitor['query']};\n\n")
    return {
        MONITORS_JSON: json.dumps(document, indent=2, sort_keys=True) + "\n",
        MONITORS_SQL: "".join(lines),
    }


def monitors_artifact(ctx: ArtifactContext) -> dict[str, str]:
    return render_monitors(ctx.project, ctx.compiled)
