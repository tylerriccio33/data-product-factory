"""Built-in artifact generators: the data catalog entry and the product's generated docs."""

from __future__ import annotations

import json
from typing import Any

from dpf.plugins.api import CoreArtifactContext
from dpf.project import Product, Project
from dpf.sql.analysis import ProductAnalysis


def catalog_entry(
    project: Project,
    analysis: ProductAnalysis,
    product: Product,
    sensitive: dict[tuple[str, str], list[str]] | None = None,
) -> dict[str, Any]:
    outputs: dict[str, Any] = {}
    sensitive = sensitive or {}
    for name, output in sorted(product.contract.outputs.items()):
        lineage = analysis.lineage.get(name, {})
        outputs[name] = {
            "description": output.description,
            "grain": output.grain,
            "columns": [
                {
                    "name": column.name,
                    "type": column.type,
                    "nullable": column.nullable,
                    "classification": column.classification,
                    "description": column.description,
                    "lineage": sorted(str(ref) for ref in lineage.get(column.name, set())),
                    **(
                        {"sensitive_sources": sensitive[name, column.name]}
                        if (name, column.name) in sensitive
                        else {}
                    ),
                }
                for column in output.columns
            ],
        }
    sla = product.contract.sla
    return {
        "name": product.name,
        "version": product.spec.version,
        "owner": product.spec.owner,
        "domain": product.spec.domain,
        "description": product.spec.description,
        "tags": product.spec.tags,
        "use_cases": [use.model_dump() for use in product.spec.use_cases],
        "sla": {
            "freshness_seconds": int(sla.freshness.total_seconds()),
            "schedule_seconds": int(sla.schedule.total_seconds()),
        },
        "consumes": {
            "sources": sorted(product.spec.consumes.sources),
            "products": sorted(d.product for d in product.spec.consumes.products),
        },
        "consumed_by": project.consumers(product.name),
        "outputs": outputs,
    }


def pii_lineage_artifact(ctx: CoreArtifactContext) -> dict[str, str]:
    """Where each sensitive source column went, and how each output column was classified."""
    from dpf.pii import pii_report

    report = pii_report(ctx.project, ctx.project_analysis, ctx.compiled.product)
    return {"pii_lineage.json": json.dumps(report, indent=2, sort_keys=True) + "\n"}


def catalog_artifact(ctx: CoreArtifactContext) -> dict[str, str]:
    from dpf.pii import pii_report

    product = ctx.compiled.product
    report = pii_report(ctx.project, ctx.project_analysis, product)
    sensitive = {
        (c["output"], c["column"]): sorted(
            f"{s['source']} ({s['tag']}, {s['influence']})" for s in c["sources"]
        )
        for c in report["columns"]
        if c["sources"]
    }
    entry = catalog_entry(ctx.project, ctx.project_analysis.of(product.name), product, sensitive)
    return {"catalog.json": json.dumps(entry, indent=2, sort_keys=True) + "\n"}


def docs_artifact(ctx: CoreArtifactContext) -> dict[str, str]:
    product = ctx.compiled.product
    entry = catalog_entry(ctx.project, ctx.project_analysis.of(product.name), product)
    lines = [
        f"# {product.name} v{product.spec.version}",
        "",
        product.spec.description,
        "",
        f"- **Owner:** {product.spec.owner}",
        f"- **Domain:** {product.spec.domain}",
        f"- **Freshness SLA:** {product.contract.sla.freshness}",
        f"- **Build schedule:** {product.contract.sla.schedule}",
        "",
    ]
    if product.spec.use_cases:
        lines += ["## Use cases", ""]
        lines += [f"- **{u.name}** ({u.consumer}): {u.description}" for u in product.spec.use_cases]
        lines.append("")
    for name, output in entry["outputs"].items():
        lines += [
            f"## {name}",
            "",
            output["description"],
            "",
            f"Grain: `{', '.join(output['grain'])}`",
            "",
            "| Column | Type | Null | Class | Description | Lineage |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for col in output["columns"]:
            lineage = "<br>".join(f"`{ref}`" for ref in col["lineage"]) or "derived"
            nullable = "yes" if col["nullable"] else "no"
            lines.append(
                f"| `{col['name']}` | {col['type']} | {nullable} | {col['classification']} "
                f"| {col['description']} | {lineage} |"
            )
        lines.append("")
    checks = ctx.compiled.checks
    lines += ["## Generated checks", ""]
    lines += [f"- `{check.id}`: {check.description}" for check in checks]
    lines.append("")
    if product.readme:
        lines += ["---", "", product.readme.rstrip(), ""]
    return {"README.md": "\n".join(lines)}
