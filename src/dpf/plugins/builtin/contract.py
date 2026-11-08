"""contract.schema and contract.consumers: the contract matches the SQL, and every consumer still
resolves against it."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from sqlglot import exp
from sqlglot.optimizer.qualify import qualify

from dpf.contract_sync import UNKNOWN_TYPE
from dpf.findings import Finding
from dpf.plugins import API_VERSION, Gate, GateContext, Registry, RuleDoc
from dpf.sql.analysis import (
    DIALECT,
    PLACEHOLDER_TYPE,
    internal_form,
    parse_query,
    schema_for,
)
from dpf.sql.types import canonical_type

DPF_API_VERSION = API_VERSION


class ContractSchemaGate(Gate):
    id = "contract.schema"
    summary = "Each model statically produces exactly the contracted columns and provable types"
    needs = ("sql.lint",)

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        contract_file = f"{ctx.product.rel_dir}/contract.yaml"
        outputs = ctx.product.contract.outputs
        if not outputs:
            yield ctx.finding(
                "CONTRACT001",
                "The contract declares no outputs",
                file=contract_file,
                hint="Run `dpf sync <product>` after writing a model.",
            )
            return
        for name in sorted(set(outputs) - set(ctx.product.models)):
            yield ctx.finding(
                "CONTRACT001",
                f"Output {name} has no model file",
                file=contract_file,
                hint=f"Create {ctx.product.rel_dir}/models/{name}.sql.",
            )
        sync = f"Run `dpf sync {ctx.product.name}`, then review the diff."
        for name, output in sorted(outputs.items()):
            model = ctx.analysis.models.get(name)
            if model is None or model.qualified is None:
                continue
            expected = {c.name: c for c in output.columns}
            actual = set(model.columns)
            for column in sorted(actual - set(expected)):
                yield ctx.finding(
                    "CONTRACT002",
                    f"{name}.{column} is produced by the model but not in the contract",
                    file=contract_file,
                    hint=sync,
                )
            for column in sorted(set(expected) - actual):
                yield ctx.finding(
                    "CONTRACT002",
                    f"{name}.{column} is in the contract but not produced by the model",
                    file=contract_file,
                    hint=sync,
                )
            for column in sorted(set(expected) & actual):
                inferred = model.types.get(column)
                wanted = canonical_type(expected[column].type)
                if inferred is None:
                    yield ctx.finding(
                        "CONTRACT004",
                        f"{name}.{column}: its type can't be proven statically",
                        file=model.model.path,
                        hint=(
                            "Wrap the expression in CAST(... AS <the real type>) and declare that "
                            "type in the contract."
                            if wanted == UNKNOWN_TYPE
                            else f"Wrap the expression in CAST(... AS {wanted})."
                        ),
                    )
                elif inferred != wanted:
                    yield ctx.finding(
                        "CONTRACT003",
                        f"{name}.{column}: the contract says {wanted}, the model produces "
                        f"{inferred}",
                        file=contract_file,
                        hint="Add an explicit CAST in the model, or change the contract.",
                    )
            for column in output.grain:
                if column not in expected:
                    yield ctx.finding(
                        "CONTRACT005",
                        f"{name}: grain column {column} is not in the contract",
                        file=contract_file,
                    )
                elif expected[column].nullable:
                    yield ctx.finding(
                        "CONTRACT005",
                        f"{name}: grain column {column} must be nullable: false",
                        file=contract_file,
                    )
        yield from self._outer_join_nulls(ctx)
        yield from self._custom_checks(ctx)

    def _outer_join_nulls(self, ctx: GateContext) -> Iterator[Finding]:
        for name, output in sorted(ctx.product.contract.outputs.items()):
            analysis = ctx.analysis.models.get(name)
            query = analysis.qualified if analysis else None
            if not isinstance(query, exp.Select):
                continue
            outer = {
                join.alias_or_name
                for join in query.args.get("joins") or []
                if (join.side or "").upper() in {"LEFT", "FULL"}
            }
            for projection in query.selects:
                inner = projection.unalias()
                if isinstance(inner, exp.Cast):
                    inner = inner.this
                column = output.column(projection.alias_or_name)
                if (
                    isinstance(inner, exp.Column)
                    and inner.table in outer
                    and column is not None
                    and not column.nullable
                ):
                    yield ctx.finding(
                        "CONTRACT006",
                        f"{name}.{column.name} is nullable: false but comes from the outer "
                        f"side of a join ({inner.table})",
                        file=ctx.product.models[name].path,
                        hint="Wrap it in COALESCE, or declare it nullable.",
                    )

    def _custom_checks(self, ctx: GateContext) -> Iterator[Finding]:
        schema = schema_for(ctx.project, ctx.product)
        schema["model"][ctx.product.name] = {
            name: dict.fromkeys(model.columns, PLACEHOLDER_TYPE)
            for name, model in ctx.analysis.models.items()
        }
        names = set(ctx.product.models)
        for name, output in sorted(ctx.product.contract.outputs.items()):
            for check in output.checks:
                try:
                    ast = internal_form(parse_query(check.sql), ctx.product.name, names)
                    qualify(ast, schema=schema, dialect=DIALECT, quote_identifiers=False)
                except Exception as exc:  # the check will never run, so it guarantees nothing
                    yield ctx.finding(
                        "CONTRACT007",
                        f"{name}: custom check {check.name!r} is invalid: "
                        f"{str(exc).splitlines()[0]}",
                        file=f"{ctx.product.rel_dir}/contract.yaml",
                    )


class ConsumersGate(Gate):
    id = "contract.consumers"
    summary = "Downstream products still resolve against this contract"

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        name = ctx.product.name
        contract_file = f"{ctx.product.rel_dir}/contract.yaml"
        for consumer in ctx.project.consumers(name):
            analysis = ctx.project_analysis.of(consumer)
            for model in analysis.models.values():
                for table in model.ast.find_all(exp.Table) if model.ast else []:
                    if (
                        table.catalog == "product"
                        and table.db == name
                        and table.name not in ctx.product.contract.outputs
                    ):
                        yield ctx.finding(
                            "CONSUMER002",
                            f"Consumer {consumer} model {model.model.name} reads output "
                            f"{table.name}, which this contract no longer offers",
                            file=contract_file,
                        )
            # A removed column stops the consumer from resolving at all, so its analysis has the
            # precise failure. Report it here too: the producer is who has to know.
            for finding in analysis.findings:
                if finding.rule != "SQL010":
                    continue
                model = next(
                    (m for m in analysis.models.values() if m.model.path == finding.file), None
                )
                if model and any(r.kind == "product" and r.namespace == name for r in model.refs):
                    yield ctx.finding(
                        "CONSUMER002",
                        f"Consumer {consumer} no longer resolves: {finding.message}",
                        file=contract_file,
                        hint="Restore the column, or coordinate the change with the consumer.",
                    )


RULE_DOCS = [
    RuleDoc("CONTRACT001", "A contract output has no model, or the contract declares none"),
    RuleDoc("CONTRACT002", "Model columns differ from the contract", fix="`dpf sync`."),
    RuleDoc("CONTRACT003", "A model column's type differs from the contract"),
    RuleDoc(
        "CONTRACT004",
        "A published column's type cannot be proven statically",
        "With no database to ask, types are only inferred where Trino's answer is certain.",
        "Wrap the expression in CAST(... AS <type>).",
    ),
    RuleDoc("CONTRACT005", "A grain column is missing from the contract or nullable"),
    RuleDoc(
        "CONTRACT006",
        "A non-nullable column comes unprotected from the outer side of a join",
        fix="Wrap it in COALESCE, or mark it nullable.",
    ),
    RuleDoc("CONTRACT007", "A custom check does not bind against the outputs"),
    RuleDoc("CONSUMER002", "A consumer reads a column this contract no longer offers"),
]


def register(registry: Registry, options: dict[str, Any]) -> None:
    registry.add_gate(ContractSchemaGate)
    registry.add_gate(ConsumersGate)
    for doc in RULE_DOCS:
        registry.add_rule_doc(doc)
