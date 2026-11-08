"""runtime.duckdb: run the product's bundle on DuckDB against fixture data (docs/RUNTIME.md).

It is a RUNTIME gate, so `dpf lint` skips it; `dpf done` shows it as "Tests pass" and, for the
SNAP rules, "Snapshots match". `dpf test` runs the same `run_on_duckdb` and prints the full report.
A run that published is compared with products/<p>/snapshots/*.csv in the same DuckDB session.
"""

from __future__ import annotations

from typing import Any

from dpf.findings import GateKind, GateOutcome
from dpf.plugins import API_VERSION, Gate, GateContext, Registry, RuleDoc
from dpf.runtime import RuntimeUnavailableError
from dpf.runtime.runner import PUBLISHED, run_on_duckdb

DPF_API_VERSION = API_VERSION
RUN_PHASES = {"checks", "build", "publish"}


class DuckDbRuntimeGate(Gate):
    id = "runtime.duckdb"
    summary = "Run setup, build, and every check on DuckDB with fixtures; publish only if clean"
    kind = GateKind.RUNTIME
    needs = ("contract.schema",)

    def run(self, ctx: GateContext) -> GateOutcome:
        name = ctx.product.name
        try:
            report = run_on_duckdb(ctx.project, ctx.project_analysis, name, ctx.env)
        except RuntimeUnavailableError as exc:
            finding = ctx.finding("RUNTIME001", str(exc), hint="uv sync --extra runtime")
            return GateOutcome(findings=[finding], metrics={"published": False})
        contract_file = f"{ctx.product.rel_dir}/contract.yaml"
        # This product's problems only: an upstream product reports its own.
        own = [*report.issues, *(i for p in report.products if p.product == name for i in p.issues)]
        findings = [
            ctx.finding(
                i.rule,
                i.message,
                i.severity,
                file=i.file or (contract_file if i.phase in RUN_PHASES else None),
            )
            for i in own
        ]
        checks = [c for p in report.products for c in p.checks]
        metrics = {
            "status": report.status,
            "checks_run": len(checks),
            "checks_failed": sum(1 for c in checks if c.status != "passed"),
            "published": report.status == PUBLISHED,
        }
        return GateOutcome(findings=findings, metrics=metrics)


RULE_DOCS = [
    RuleDoc(
        "RUNTIME001",
        "The DuckDB runtime is not installed",
        "runtime.duckdb needs the optional duckdb package, so it cannot say anything.",
        "`uv sync --extra runtime`.",
    ),
    RuleDoc(
        "RUNTIME002",
        "A source table has no fixture, so the runtime would prove nothing",
        "The run needs test data for every source in the product's closure. Without it the gate "
        "refuses to pass rather than run on empty tables.",
        "Add fixtures/<catalog>/<table>.csv. See docs/RUNTIME.md.",
    ),
    RuleDoc(
        "RUNTIME003",
        "A setup, build, or publish statement cannot be transpiled faithfully or failed to run",
        "Statements are derived from the Trino bundle with sqlglot at run time. One with no "
        "faithful DuckDB form is reported, never skipped.",
        "Fix the SQL if it is wrong. If it is valid Trino that DuckDB can't express, rewrite it "
        "in a portable form.",
    ),
    RuleDoc(
        "RUNTIME004",
        "A generated check returned violating rows on the fixtures",
        "An ERROR check blocks publish; a warning check is reported and does not.",
        "Fix the model or the contract, or the fixture if it is unrealistic. "
        "Run `dpf test PRODUCT` to see sample rows.",
    ),
    RuleDoc(
        "RUNTIME005",
        "A fixture is invalid or could not be loaded",
        "Wrong columns, a NULL in a NOT NULL catalog column, or a value that does not cast.",
        "Fix the CSV so it matches the catalog types.",
    ),
    RuleDoc(
        "RUNTIME006",
        "A check could not be transpiled or run, so it counts as failed",
        "A check that cannot run proves nothing, and is never treated as a pass.",
        "Fix the check SQL, or the custom check that produced it.",
    ),
    RuleDoc(
        "SNAP001",
        "A published output differs from its committed snapshot",
        "The DuckDB run on the fixtures produced rows that differ from "
        "products/<product>/snapshots/<output>.csv. The message shows the row counts and a few "
        "missing and extra rows.",
        "If the change is intended, run `dpf test --update-snapshots`, review the CSV diff, and "
        "commit it. Otherwise fix the model.",
    ),
    RuleDoc(
        "SNAP002",
        "An output has no snapshot",
        "Every published output needs a committed snapshot, so a run is compared with an expected "
        "result. A missing snapshot blocks.",
        "Run `dpf test --update-snapshots`, review the CSVs, and commit them.",
    ),
    RuleDoc(
        "RUNTIME007",
        "A product was not run because an upstream product did not publish",
        fix="Fix the upstream product's findings first.",
    ),
]


def register(registry: Registry, options: dict[str, Any]) -> None:
    registry.add_gate(DuckDbRuntimeGate)
    for doc in RULE_DOCS:
        registry.add_rule_doc(doc)
