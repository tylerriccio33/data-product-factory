"""lineage.policy: column lineage proves sensitive source data is classified, or never published.

Options: `forbidden_tags` (default `[restricted]`), source column tags that may reach no output."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from dpf.findings import Finding, Severity
from dpf.plugins import API_VERSION, Gate, GateContext, Registry, RuleDoc

DPF_API_VERSION = API_VERSION


class LineagePolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Source columns with these tags may never reach any product output.
    forbidden_tags: list[str] = Field(default_factory=lambda: ["restricted"])


class LineagePolicyGate(Gate):
    id = "lineage.policy"
    summary = "Column-level lineage proves sensitive data is classified, or never published"
    options = LineagePolicyConfig()
    needs = ("sql.lint",)

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        from dpf.pii import violations

        contract_file = f"{ctx.product.rel_dir}/contract.yaml"
        for problem in violations(
            ctx.project, ctx.project_analysis, ctx.product, set(self.options.forbidden_tags)
        ):
            severity = Severity.WARNING if problem.warning else Severity.ERROR
            yield ctx.finding(
                problem.rule, problem.message, severity, file=contract_file, hint=problem.hint
            )


RULE_DOCS = [
    RuleDoc(
        "LINEAGE001",
        "A tagged source column reaches an output classified less sensitive than its tag",
        "Lineage follows renames, CASTs, hashes, CASE, concatenation, aggregates, subqueries, "
        "CTEs, UNION branches, UNNEST, sibling models, and consumed products. A source tagged "
        "pii needs classification pii (or restricted) on every output column that is computed "
        "from it, including one that only uses it in a CASE condition.",
        "Set the contract classification to the tag, or stop selecting the column.",
    ),
    RuleDoc("LINEAGE002", "A column with a forbidden tag reaches an output"),
    RuleDoc(
        "LINEAGE003",
        "A product weakens a pii or restricted classification from its upstream product",
    ),
    RuleDoc(
        "LINEAGE004",
        "A tagged source column only shapes which rows exist (WHERE, JOIN, GROUP BY, HAVING)",
        "The column never appears in an output's value, so this is a warning, not an error. "
        "Row counts and groupings can still reveal it, for example a filter on one person.",
        "Confirm the output cannot be used to infer the column, or classify the output at "
        "least as sensitive as the tag.",
    ),
]


def register(registry: Registry, options: dict[str, Any]) -> None:
    config = LineagePolicyConfig.model_validate(options)
    registry.add_gate(type(LineagePolicyGate.__name__, (LineagePolicyGate,), {"options": config}))
    for doc in RULE_DOCS:
        registry.add_rule_doc(doc)
