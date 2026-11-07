"""Generate contract.yaml from the SQL: types by inference, metadata through lineage.

An agent writes the SELECT and this writes the mechanical part. Anything a human or agent has
already written, such as descriptions and checks, is preserved.
"""

from __future__ import annotations

from typing import Any

import yaml
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, build_scope

from dpf.errors import FactoryError
from dpf.pii import CLASSIFICATION_RANK as _RANK
from dpf.pii import TAG_CLASSIFICATION
from dpf.project import Product, Project
from dpf.sql.analysis import ColumnRef, ModelAnalysis, ProjectAnalysis

UNKNOWN_TYPE = "UNKNOWN"


def _is_passthrough(model: ModelAnalysis, column: str) -> bool:
    """True when a column is its parent, unchanged apart from a cast. Only then does the parent's
    description still apply: tenure_days is not "when the relationship began"."""
    query = model.qualified
    if not isinstance(query, exp.Select):
        return False
    root = build_scope(query)
    if root is None:
        return False

    def direct(scope: Scope, name: str) -> bool:
        select = scope.expression
        if not isinstance(select, exp.Select):
            return False
        for projection in select.selects:
            if projection.alias_or_name != name:
                continue
            inner = projection.unalias()
            while isinstance(inner, exp.Cast | exp.Paren):
                inner = inner.this
            if not isinstance(inner, exp.Column):
                return False
            source = scope.sources.get(inner.table)
            if isinstance(source, Scope):
                return direct(source, inner.name)
            return isinstance(source, exp.Table)
        return False

    return direct(root, column)


def _inherited(project: Project, refs: set[ColumnRef], passthrough: bool) -> tuple[str, str]:
    """Returns (description, classification). Sensitivity always flows through a derivation."""
    descriptions: list[str] = []
    classification = "internal"
    for ref in sorted(refs):
        parts = ref.table.split(".")
        if parts[0] == "source" and len(parts) == 3:
            table = project.source_table(f"{parts[1]}.{parts[2]}")
            column = table.column(ref.column) if table else None
            if column:
                descriptions.append(column.description)
                for tag in column.tags:
                    inherited = TAG_CLASSIFICATION.get(tag)
                    if inherited and _RANK[inherited] > _RANK[classification]:
                        classification = inherited
        elif parts[0] == "product" and len(parts) == 3 and parts[1] in project.products:
            output = project.products[parts[1]].contract.outputs.get(parts[2])
            column = output.column(ref.column) if output else None
            if column:
                descriptions.append(column.description)
                if _RANK[column.classification] > _RANK[classification]:
                    classification = column.classification
    usable = passthrough and len(refs) == 1 and descriptions
    return (descriptions[0] if usable else ""), classification


def _synced_column(
    project: Project,
    product: Product,
    output: str,
    name: str,
    type_: str | None,
    refs: set[ColumnRef],
    passthrough: bool,
) -> dict[str, Any]:
    existing = product.contract.outputs.get(output)
    column = existing.column(name) if existing else None
    description, classification = _inherited(project, refs, passthrough)
    if column is None:
        return {
            "name": name,
            "type": type_ or UNKNOWN_TYPE,
            "description": description,
            "nullable": True,
            "classification": classification,
        }
    document = column.model_dump(mode="json", exclude_defaults=True)
    # A real choice from the author must survive a sync, so only fill in what is empty.
    document["name"] = name
    document["type"] = type_ or column.type
    document["description"] = column.description or description
    document["nullable"] = column.nullable
    document["classification"] = column.classification
    return document


def _duration(seconds: float) -> str:
    total = int(seconds)
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if total % size == 0:
            return f"{total // size}{unit}"
    return f"{total}s"


def sync_contract(
    project: Project,
    analysis: ProjectAnalysis,
    name: str,
) -> str:
    """Returns the regenerated contract.yaml text."""
    product = project.products[name]
    outputs = sorted(product.contract.outputs)
    missing = [o for o in outputs if o not in product.models]
    if missing:
        raise FactoryError(
            f"No model file for output(s) {', '.join(missing)} of {name}: "
            f"add {product.rel_dir}/models/<output>.sql, or remove the entry from contract.yaml"
        )

    product_analysis = analysis.of(name)
    document: dict[str, Any] = {"outputs": {}}
    for output in outputs:
        model = product_analysis.models[output]
        if model.qualified is None:
            raise FactoryError(
                f"Cannot sync: model {output} doesn't pass analysis. Run `dpf lint {name}`."
            )
        lineage = product_analysis.lineage.get(output, {})
        existing = product.contract.outputs.get(output)
        columns = [
            _synced_column(
                project,
                product,
                output,
                column,
                model.types.get(column),
                lineage.get(column, set()),
                _is_passthrough(model, column),
            )
            for column in model.columns
        ]
        grain = (existing.grain if existing else []) or sorted(min(model.keys, key=len, default=[]))
        entry: dict[str, Any] = {
            "description": existing.description if existing else "",
            "grain": grain,
            "columns": columns,
        }
        for column in columns:
            if column["name"] in grain:
                column["nullable"] = False
        if existing and existing.min_rows != 1:
            entry["min_rows"] = existing.min_rows
        if existing and existing.table.model_dump(exclude_defaults=True):
            entry["table"] = existing.table.model_dump(exclude_defaults=True)
        if existing and existing.checks:
            entry["checks"] = [c.model_dump(mode="json") for c in existing.checks]
        document["outputs"][output] = entry
    document["sla"] = {
        "freshness": _duration(product.contract.sla.freshness.total_seconds()),
        "schedule": _duration(product.contract.sla.schedule.total_seconds()),
    }
    return yaml.safe_dump(document, sort_keys=False, width=100)
