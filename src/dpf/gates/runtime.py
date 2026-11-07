"""The runtime gate: run the product's bundle on a local engine against fixture data."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Literal

from pydantic import BaseModel, ConfigDict

from dpf.findings import Finding, GateOutcome
from dpf.plugins.api import Gate, GateContext, RuleDoc
from dpf.runtime import RuntimeUnavailableError, create_engine
from dpf.runtime.duckdb_engine import duckdb_version
from dpf.runtime.fixtures import fixtures_hash
from dpf.runtime.runner import run_product


class RuntimeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    engine: Literal["duckdb"] = "duckdb"


class DuckDbRuntimeGate(Gate):
    id = "runtime.duckdb"
    summary = "Run setup, build, and every check on DuckDB with fixtures; publish only if clean"
    Config = RuntimeConfig

    def cacheable(self, ctx: GateContext) -> bool:
        # With as_of: now the result depends on the wall clock.
        return ctx.project.config.environments[ctx.env].as_of != "now"

    def extra_inputs(self, ctx: GateContext) -> object:
        return {
            "fixtures": fixtures_hash(ctx.project, ctx.project.closure_sources(ctx.product.name)),
            "duckdb": duckdb_version(),
            "fixtures_dir": ctx.project.config.fixtures_dir,
        }

    def run(self, ctx: GateContext) -> GateOutcome | Iterator[Finding]:
        try:
            engine = create_engine(ctx.config.engine)
        except RuntimeUnavailableError as exc:
            return GateOutcome(
                findings=[ctx.finding("RUNTIME001", str(exc), hint="uv sync --extra runtime")]
            )
        try:
            report = run_product(
                ctx.project, ctx.project_analysis, ctx.product.name, ctx.env, engine
            )
        finally:
            engine.close()
        contract_file = f"{ctx.product.rel_dir}/contract.yaml"
        findings = [
            ctx.finding(
                issue.rule,
                issue.message,
                issue.severity,
                file=contract_file if issue.phase in {"checks", "build", "publish"} else None,
            )
            for issue in report.all_issues
        ]
        checks = [c for p in report.products for c in p.checks]
        metrics = {
            "status": report.status,
            "checks_run": len(checks),
            "checks_failed": sum(1 for c in checks if c.status != "passed"),
            "published": all(p.published for p in report.products) and bool(report.products),
        }
        return GateOutcome(findings=findings, metrics=metrics)


RUNTIME_RULE_DOCS = [
    RuleDoc(
        "RUNTIME001",
        "The DuckDB runtime is not installed",
        "runtime.duckdb needs the optional duckdb package, so it cannot say anything.",
        "`uv sync --extra runtime`, or remove the gate from the pipeline.",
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
        "Run `dpf run PRODUCT` to see sample rows.",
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
        "RUNTIME007",
        "A product was not run because an upstream product did not publish",
        fix="Fix the upstream product's findings first.",
    ),
]
