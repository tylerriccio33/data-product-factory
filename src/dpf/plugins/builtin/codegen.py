"""codegen.verify: the bundle is reproducible, valid Trino, inside its footprint, and complete."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from dpf.codegen import (
    SQL_FILES,
    CompiledProduct,
    compile_product,
    parse_checks,
    render_bundle,
    split_script,
)
from dpf.findings import Finding
from dpf.monitors import MONITORS_JSON, SNAPSHOTS_SUFFIX, expected_monitor_ids
from dpf.plugins import API_VERSION, Gate, GateContext, Registry, RuleDoc
from dpf.sql.analysis import (
    DIALECT,
    cte_names,
)

DPF_API_VERSION = API_VERSION


class CodegenVerifyGate(Gate):
    id = "codegen.verify"
    summary = "The bundle is reproducible, valid Trino, stays in its footprint, and is complete"
    needs = ("contract.schema",)

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        name = ctx.product.name

        def render() -> dict[str, str]:
            compiled = compile_product(ctx.project, ctx.project_analysis, name, ctx.env)
            return render_bundle(ctx.project, ctx.project_analysis, compiled)

        first, second = render(), render()
        for path in sorted(set(first) | set(second)):
            if first.get(path) != second.get(path):
                yield ctx.finding(
                    "CG001",
                    f"Generated file {path} differs between identical compilations",
                    hint="An artifact generator is using a clock, randomness, or unordered data.",
                )

        compiled = compile_product(ctx.project, ctx.project_analysis, name, ctx.env)
        allowed = self._footprint(ctx, compiled)
        statements = [
            (path, statement)
            for path in (SQL_FILES[0], SQL_FILES[1], SQL_FILES[3])
            for statement in split_script(first[path])
        ]
        statements.extend((SQL_FILES[2], sql) for _, sql in parse_checks(first[SQL_FILES[2]]))
        present: set[str] = set()
        if MONITORS_JSON in first:
            for monitor in json.loads(first[MONITORS_JSON])["monitors"]:
                present.add(monitor["id"])
                statements.append((MONITORS_JSON, monitor["query"]))
        for expected in expected_monitor_ids(ctx.project, ctx.product):
            if expected not in present:
                yield ctx.finding(
                    "MON001",
                    f"No generated SLA monitor {expected}",
                    file=f"{ctx.product.rel_dir}/contract.yaml",
                    hint="A plugin replaced the built-in `monitors` artifact: restore it.",
                )
        for path, statement in statements:
            label = f"<generated>/{path}"
            try:
                ast = sqlglot.parse_one(statement, dialect=DIALECT)
            except ParseError as exc:
                yield ctx.finding(
                    "CG002",
                    f"Generated statement doesn't parse: {str(exc).splitlines()[0]}",
                    file=label,
                )
                continue
            cte = cte_names(ast)
            for table in ast.find_all(exp.Table):
                # Iceberg metadata tables ("t$snapshots") live inside their table's footprint.
                parts = (table.catalog, table.db, table.name.removesuffix(SNAPSHOTS_SUFFIX))
                if not table.catalog and table.name in cte:
                    continue
                if parts not in allowed and (table.catalog, table.db) not in allowed:
                    yield ctx.finding(
                        "CG003",
                        f"{'.'.join(p for p in parts if p)} is outside this product's footprint",
                        file=label,
                        hint="A custom check or model is reading something undeclared.",
                    )

        check_ids = {c.id for c in compiled.checks}
        for output_name, output in sorted(ctx.product.contract.outputs.items()):
            required = [f"{output_name}.grain", f"{output_name}.min_rows"]
            required += [
                f"{output_name}.{c.name}.not_null" for c in output.columns if not c.nullable
            ]
            for check in required:
                if check not in check_ids:
                    yield ctx.finding("CG004", f"No generated check for guarantee {check}")
            known = {c.name for c in output.columns}
            layout = [*output.table.partitioning, *output.table.sorted_by]
            for expression in layout:
                names = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", expression)
                # Transforms read like month(col) or bucket(col, 16); sort keys may add a direction.
                columns = [
                    n
                    for n in names
                    if n.lower()
                    not in {"year", "month", "day", "hour", "bucket", "truncate", "asc", "desc"}
                ]
                for column in columns:
                    if column not in known:
                        yield ctx.finding(
                            "CG005",
                            f"{output_name}: table layout {expression!r} names unknown column "
                            f"{column!r}",
                            file=f"{ctx.product.rel_dir}/contract.yaml",
                        )

    def _footprint(self, ctx: GateContext, compiled: CompiledProduct) -> set[tuple[str, ...]]:
        naming = compiled.naming
        name = ctx.product.name
        allowed: set[tuple[str, ...]] = set()
        for ref in ctx.product.spec.consumes.sources:
            table = ctx.project.source_table(ref)
            if table:
                allowed.add(naming.source_parts(table.physical))
        for dependency in ctx.product.spec.consumes.products:
            upstream = ctx.project.products.get(dependency)
            for output in upstream.contract.outputs if upstream else {}:
                allowed.add(naming.published_parts(dependency, output))
        for maker in (naming.staging_parts, naming.intermediate_parts, naming.published_parts):
            allowed.add(maker(name, "")[:2])
        return allowed


RULE_DOCS = [
    RuleDoc("CG001", "Generated output differs between identical compilations"),
    RuleDoc("CG002", "A generated statement does not parse as Trino SQL"),
    RuleDoc("CG003", "Generated SQL touches a table outside the product's declared footprint"),
    RuleDoc("CG004", "A contract guarantee has no generated check"),
    RuleDoc("CG005", "A contract's physical layout refers to an unknown column"),
    RuleDoc(
        "MON001",
        "A contract SLA or source freshness promise has no generated monitor",
        "Each output's freshness SLA and each consumed source with a freshness_sla must have a "
        "monitor in monitors.json. The built-in monitors artifact always generates them.",
        "Remove the plugin that overrides the `monitors` artifact.",
    ),
]


def register(registry: Registry, options: dict[str, Any]) -> None:
    registry.add_gate(CodegenVerifyGate)
    for doc in RULE_DOCS:
        registry.add_rule_doc(doc)
