"""Read-only views of a project: lineage, the product graph, source catalogs, rule docs.

These are plain functions that return data. They have no command of their own; the `done`
command exposes them.
"""

from __future__ import annotations

from typing import Any

from dpf.errors import FactoryError
from dpf.project import Project
from dpf.sql.analysis import ProjectAnalysis


def lineage_document(project: Project, product: str, column: str | None = None) -> dict[str, Any]:
    """Column-level lineage per output, down to source tables and upstream products."""
    if product not in project.products:
        raise FactoryError(f"Unknown product {product!r}")
    analysis = ProjectAnalysis(project).of(product)
    document = {
        output: {c: sorted(str(r) for r in refs) for c, refs in analysis.lineage[output].items()}
        for output in project.products[product].contract.outputs
        if output in analysis.lineage
    }
    if column:
        output_name, _, column_name = column.partition(".")
        document = {output_name: document.get(output_name, {})}
        if column_name:
            document[output_name] = {column_name: document[output_name].get(column_name, [])}
    return document


def pii_document(project: Project, product: str, column: str | None = None) -> dict[str, Any]:
    """Where tagged source columns went, optionally narrowed to `output[.column]`."""
    from dpf.pii import pii_report

    if product not in project.products:
        raise FactoryError(f"Unknown product {product!r}")
    report = pii_report(project, ProjectAnalysis(project), project.products[product])
    if column:
        output_name, _, column_name = column.partition(".")
        report["columns"] = [
            c
            for c in report["columns"]
            if c["output"] == output_name and (not column_name or c["column"] == column_name)
        ]
    return report


def graph_document(project: Project) -> list[dict[str, Any]]:
    """Products in build order, with their upstreams and consumers."""
    return [
        {
            "product": name,
            "version": project.products[name].spec.version,
            "upstream": project.upstream(name),
            "consumers": project.consumers(name),
            "sources": sorted(project.products[name].spec.consumes.sources),
        }
        for name in project.topo_order
    ]


def catalog_document(project: Project, ref: str | None = None) -> list[dict[str, Any]]:
    """Source tables, optionally narrowed to `catalog` or `catalog.table`."""
    catalog_name, _, table_name = (ref or "").partition(".")
    return [
        {"catalog": catalog.name, **table.model_dump(mode="json")}
        for catalog in project.catalogs.values()
        for table in catalog.tables.values()
        if (not catalog_name or catalog.name == catalog_name)
        and (not table_name or table.name == table_name)
    ]


def explain_rule(project: Project, rule: str) -> dict[str, str]:
    """A finding's rule: what it means and how to fix it."""
    doc = project.registry.rule_docs.get(rule.upper())
    if doc is None:
        raise FactoryError(f"No documentation for rule {rule!r}")
    return {"id": doc.id, "summary": doc.summary, "explanation": doc.explanation, "fix": doc.fix}
