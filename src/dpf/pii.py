"""Proof that sensitivity tags on source columns follow through to every data product.

A source catalog tags columns (`pii`, `restricted`). Column lineage says which source columns each
output column is computed from, across sibling models and across consumed products. The contract
says how sensitive each output column is declared to be. This module joins the three:

* direct influence: the tagged column feeds the value of the output column, anywhere in its
  projection expression (including CASE conditions: a bucket of a tagged value still tells you
  something about it). The output must be classified at least as sensitive as the tag.
* indirect influence: the tagged column only decides which rows exist or how they group (WHERE,
  JOIN ON, GROUP BY, HAVING, QUALIFY, ORDER BY). Reported separately, as a warning.

The tracer follows lineage through sibling models and into upstream products, recording the path,
so the report can answer "where did this PII go?".
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from dpf.project import Product, Project
from dpf.sql.analysis import ColumnRef, ProjectAnalysis

CLASSIFICATION_RANK = {"public": 0, "internal": 1, "confidential": 2, "pii": 3, "restricted": 4}
# Source tags that demand a minimum classification downstream, and what that classification is.
TAG_CLASSIFICATION = {"pii": "pii", "restricted": "restricted"}
DEFAULT_FORBIDDEN = ("restricted",)
DIRECT = "direct"
INDIRECT = "indirect"


@dataclass(frozen=True)
class Hit:
    source: ColumnRef
    influence: str
    # Output column first, source column last, each hop as product.model.column.
    path: tuple[str, ...]
    # Upstream product outputs crossed on the way, nearest first.
    products: tuple[str, ...] = ()


@dataclass(frozen=True)
class Violation:
    rule: str
    warning: bool
    output: str
    column: str
    message: str
    hint: str


def sensitive_tag(project: Project, ref: ColumnRef) -> str | None:
    """The most demanding sensitive tag on a source column, or None."""
    parts = ref.table.split(".")
    if parts[0] != "source" or len(parts) != 3:
        return None
    table = project.source_table(f"{parts[1]}.{parts[2]}")
    column = table.column(ref.column) if table else None
    tags = [t for t in (column.tags if column else []) if t in TAG_CLASSIFICATION]
    return max(tags, key=lambda t: CLASSIFICATION_RANK[TAG_CLASSIFICATION[t]], default=None)


class Tracer:
    """Follows column lineage down to source columns, keeping the path taken."""

    def __init__(self, project: Project, analysis: ProjectAnalysis) -> None:
        self.project = project
        self.analysis = analysis
        self._columns: dict[tuple[str, str, str], tuple[Hit, ...]] = {}
        self._rows: dict[tuple[str, str], tuple[Hit, ...]] = {}

    def _follow(self, product: str, node: str, ref: ColumnRef, influence: str) -> list[Hit]:
        parts = ref.table.split(".")
        if ref.table.startswith(f"model.{product}."):
            subs = self.column(product, ref.table.removeprefix(f"model.{product}."), ref.column)
            crossed: tuple[str, ...] = ()
        elif parts[0] == "product" and len(parts) == 3 and parts[1] in self.project.products:
            subs = self.column(parts[1], parts[2], ref.column)
            crossed = (ref.table,)
        elif parts[0] == "source":
            return [Hit(ref, influence, (node, str(ref)))]
        else:
            return []
        return [
            Hit(
                h.source,
                INDIRECT if INDIRECT in (influence, h.influence) else DIRECT,
                (node, *h.path),
                (*crossed, *h.products),
            )
            for h in subs
        ]

    def column(self, product: str, model: str, column: str) -> tuple[Hit, ...]:
        """Hits that feed the value of a model column."""
        key = (product, model, column)
        if key not in self._columns:
            analysis = self.analysis.of(product).models.get(model)
            hits: list[Hit] = []
            if analysis is not None:
                node = f"{product}.{model}.{column}"
                for ref in sorted(analysis.lineage.get(column, set())):
                    hits += self._follow(product, node, ref, DIRECT)
            self._columns[key] = tuple(hits)
        return self._columns[key]

    def rows(self, product: str, model: str) -> tuple[Hit, ...]:
        """Hits that only shape which rows a model has, including everything it reads from."""
        key = (product, model)
        if key not in self._rows:
            self._rows[key] = ()  # guards against cycles, which SQL003 reports separately
            analysis = self.analysis.of(product).models.get(model)
            hits: list[Hit] = []
            if analysis is not None:
                node = f"{product}.{model}[rows]"
                for ref in sorted(analysis.row_influence):
                    hits += self._follow(product, node, ref, INDIRECT)
                for ref in analysis.refs:
                    if ref.kind == "model" and ref.name in self.analysis.of(product).models:
                        subs = self.rows(product, ref.name)
                        hits += [Hit(h.source, INDIRECT, (node, *h.path), h.products) for h in subs]
                    elif ref.kind == "product" and ref.namespace in self.project.products:
                        subs = self.rows(ref.namespace, ref.name)
                        crossed = (f"product.{ref.namespace}.{ref.name}",)
                        hits += [
                            Hit(h.source, INDIRECT, (node, *h.path), (*crossed, *h.products))
                            for h in subs
                        ]
            self._rows[key] = tuple(dict.fromkeys(hits))
        return self._rows[key]

    def output_column(self, product: str, output: str, column: str) -> list[Hit]:
        """Every hit for a published column. A source that also feeds the value is not indirect."""
        direct = list(self.column(product, output, column))
        feeds_value = {h.source for h in direct}
        head = f"{product}.{output}.{column}"
        indirect = [
            Hit(h.source, INDIRECT, (head, *h.path), h.products)
            for h in self.rows(product, output)
            if h.source not in feeds_value
        ]
        return list(dict.fromkeys([*direct, *indirect]))


def forbidden_tags(project: Project) -> set[str]:
    """The tags that `lineage.policy` forbids from reaching any output, per the pipeline."""
    from dpf.pipeline import effective_pipeline

    for stage in effective_pipeline(project).stages:
        for gate in stage.gates:
            if gate.uses == "lineage.policy":
                return set(gate.with_.get("forbidden_tags", DEFAULT_FORBIDDEN))
    return set(DEFAULT_FORBIDDEN)


def _rank(classification: str) -> int:
    return CLASSIFICATION_RANK[classification]


def violations(
    project: Project,
    analysis: ProjectAnalysis,
    product: Product,
    forbidden: set[str],
    tracer: Tracer | None = None,
) -> list[Violation]:
    tracer = tracer or Tracer(project, analysis)
    product_analysis = analysis.of(product.name)
    found: list[Violation] = []
    for name, output in sorted(product.contract.outputs.items()):
        for column in output.columns:
            label = f"{name}.{column.name}"
            actual = _rank(column.classification)

            def add(
                rule: str,
                message: str,
                hint: str,
                warning: bool = False,
                output_name: str = name,
                column_name: str = column.name,
            ) -> None:
                found.append(Violation(rule, warning, output_name, column_name, message, hint))

            flagged_products: set[str] = set()
            for ref in sorted(product_analysis.lineage.get(name, {}).get(column.name, set())):
                parts = ref.table.split(".")
                upstream = project.products.get(parts[1]) if parts[0] == "product" else None
                spec = upstream.contract.outputs.get(parts[2]) if upstream else None
                declared = spec.column(ref.column) if spec else None
                if (
                    declared
                    and _rank(declared.classification) >= _rank("pii")
                    and actual < _rank(declared.classification)
                ):
                    flagged_products.add(ref.table)
                    add(
                        "LINEAGE003",
                        f"{label} is derived from {declared.classification} column {ref} "
                        f"but classified {column.classification!r}",
                        f"Set classification: {declared.classification}, or stop selecting "
                        "the column.",
                    )
            seen: set[tuple[ColumnRef, str]] = set()
            for hit in tracer.output_column(product.name, name, column.name):
                tag = sensitive_tag(project, hit.source)
                if tag is None or (hit.source, hit.influence) in seen:
                    continue
                seen.add((hit.source, hit.influence))
                required = TAG_CLASSIFICATION[tag]
                via = f" (through {hit.products[0]})" if hit.products else ""
                if hit.influence == DIRECT and tag in forbidden:
                    if not hit.products:
                        add(
                            "LINEAGE002",
                            f"{label} is derived from {hit.source}, tagged {tag!r}, which may "
                            "not reach any data product",
                            "Remove the column. If there's a real need, take it to the data's "
                            "owner.",
                        )
                    continue
                if _rank(required) <= actual:
                    continue
                if hit.influence == INDIRECT:
                    add(
                        "LINEAGE004",
                        f"{label} is shaped by {tag} column {hit.source}{via}, only in "
                        f"filters, joins, or grouping, but classified {column.classification!r}",
                        "Confirm the column cannot be inferred from the output, or classify it "
                        f"{required}. Waive with a reason if accepted.",
                        warning=True,
                    )
                elif not hit.products or hit.products[0] not in flagged_products:
                    add(
                        "LINEAGE001",
                        f"{label} is derived from {tag} column {hit.source}{via} but classified "
                        f"{column.classification!r}",
                        f"Set classification: {required}, or stop selecting the column.",
                    )
    return found


def _waiver_for(product: Product, violation: Violation) -> dict[str, str] | None:
    for waiver in product.waivers:
        if waiver.rule == violation.rule and (
            not waiver.match or waiver.match in violation.message
        ):
            return {
                "rule": waiver.rule,
                "owner": waiver.owner,
                "reason": waiver.reason,
                "expires": waiver.expires.isoformat(),
            }
    return None


def pii_report(project: Project, analysis: ProjectAnalysis, product: Product) -> dict[str, Any]:
    """Every sensitive output column, where its sensitivity comes from, and how it was classified.

    Deterministic: waivers are listed with their expiry date, never judged against today's date.
    """
    tracer = Tracer(project, analysis)
    problems = violations(project, analysis, product, forbidden_tags(project), tracer)
    by_column: dict[tuple[str, str], list[Violation]] = {}
    for problem in problems:
        by_column.setdefault((problem.output, problem.column), []).append(problem)

    columns: list[dict[str, Any]] = []
    for name, output in sorted(product.contract.outputs.items()):
        for column in output.columns:
            grouped: dict[tuple[str, str, str], list[list[str]]] = {}
            for hit in tracer.output_column(product.name, name, column.name):
                tag = sensitive_tag(project, hit.source)
                if tag is None:
                    continue
                paths = grouped.setdefault((str(hit.source), tag, hit.influence), [])
                if list(hit.path) not in paths:
                    paths.append(list(hit.path))
            if not grouped and _rank(column.classification) < _rank("pii"):
                continue
            found = by_column.get((name, column.name), [])
            entries = [
                {"rule": f.rule, "message": f.message, "waiver": _waiver_for(product, f)}
                for f in found
            ]
            required = max(
                (TAG_CLASSIFICATION[tag] for _, tag, i in grouped if i == DIRECT),
                key=_rank,
                default=None,
            )
            if any(e["waiver"] is None and not _is_warning(found, e) for e in entries):
                status = "violation"
            elif any(e["waiver"] for e in entries):
                status = "waived"
            elif entries:
                status = "indirect"
            else:
                status = "ok"
            columns.append(
                {
                    "output": name,
                    "column": column.name,
                    "classification": column.classification,
                    "required_classification": required,
                    "status": status,
                    "sources": [
                        {
                            "source": source,
                            "tag": tag,
                            "influence": influence,
                            "paths": sorted(paths),
                        }
                        for (source, tag, influence), paths in sorted(grouped.items())
                    ],
                    "findings": entries,
                }
            )
    return {
        "product": product.name,
        "version": product.spec.version,
        "tags": dict(sorted(TAG_CLASSIFICATION.items())),
        "summary": {
            "columns": len(columns),
            **{
                s: sum(1 for c in columns if c["status"] == s)
                for s in ("ok", "indirect", "waived", "violation")
            },
        },
        "columns": columns,
    }


def _is_warning(found: list[Violation], entry: dict[str, Any]) -> bool:
    return any(f.message == entry["message"] and f.warning for f in found)
