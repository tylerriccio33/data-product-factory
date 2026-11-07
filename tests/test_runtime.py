"""The DuckDB test runtime: fixtures, transpiling, write-audit-publish, and the pipeline gate."""

from __future__ import annotations

import csv
import io
import json
import sys
from pathlib import Path

import pytest
from support import CI, load, sub, yaml_edit
from typer.testing import CliRunner

from dpf.cli import app
from dpf.codegen import compile_product, render_bundle
from dpf.pipeline import run_pipeline
from dpf.runtime import RuntimeUnavailableError, create_engine
from dpf.runtime.runner import BLOCKED, FAILED, PUBLISHED, RunReport, run_product
from dpf.runtime.transpile import TranspileError, transpile
from dpf.sql.analysis import ProjectAnalysis

cli = CliRunner()


def edit_csv(root: Path, relative: str, change) -> None:
    path = root / "fixtures" / relative
    with path.open(newline="") as handle:
        reader = csv.DictReader(handle)
        header = reader.fieldnames or []
        rows = list(reader)
    change(rows)
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=header, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    path.write_text(out.getvalue())


def run(root: Path, product: str = "customer_intel"):
    project = load(root)
    engine = create_engine("duckdb")
    report = run_product(project, ProjectAnalysis(project), product, "ci", engine)
    return report, engine


def published_tables(engine, schema: str) -> list[str]:
    rows = engine.execute(
        f"SELECT table_name FROM duckdb_tables() WHERE schema_name = '{schema}' "
        "AND database_name = 'lake_ci' ORDER BY 1"
    )
    return [r[0] for r in rows]


def checks(report: RunReport, product: str = "customer_intel") -> dict[str, str]:
    run_ = next(p for p in report.products if p.product == product)
    return {c.id: c.status for c in run_.checks}


def failed_kinds(report: RunReport) -> set[str]:
    return {c.kind for p in report.products for c in p.checks if c.status != "passed"}


# --- The good path ---------------------------------------------------------------------------


def test_given_demo_fixtures_when_run_then_both_products_publish(root: Path) -> None:
    report, engine = run(root, "attrition_signals")
    assert report.status == PUBLISHED
    assert report.exit_code == 0
    assert [p.product for p in report.products] == ["customer_intel", "attrition_signals"]
    assert published_tables(engine, "prd_customer_intel") == [
        "customer_profile",
        "product_holdings",
    ]
    assert published_tables(engine, "prd_attrition_signals") == ["attrition_features"]
    assert published_tables(engine, "wap_customer_intel") == []  # staging is dropped
    # A closed customer is not in the profile, and not in the downstream product either.
    ids = engine.execute(
        'SELECT customer_id FROM "lake_ci"."prd_attrition_signals"."attrition_features" ORDER BY 1'
    )
    assert [r[0] for r in ids] == ["C001", "C002", "C003", "C004", "C006", "C007"]
    bands = dict(
        engine.execute(
            'SELECT customer_id, attrition_band FROM "lake_ci"."prd_attrition_signals".'
            '"attrition_features"'
        )
    )
    assert bands["C004"] == "high"
    assert bands["C001"] == "low"


def test_given_a_warning_check_firing_when_run_then_it_is_reported_but_publishes(
    root: Path,
) -> None:
    report, _ = run(root)
    assert report.status == PUBLISHED
    assert checks(report)["customer_profile.credit_within_limit_sanity"] == "failed"
    assert any(i.rule == "RUNTIME004" and i.severity.value == "warning" for i in report.all_issues)


def test_given_a_run_when_compared_then_bundle_bytes_are_unchanged(root: Path) -> None:
    project = load(root)
    analysis = ProjectAnalysis(project)
    before = render_bundle(project, analysis, compile_product(project, analysis, CI[9:], "ci"))
    run(root)
    after = render_bundle(project, analysis, compile_product(project, analysis, CI[9:], "ci"))
    assert before == after
    assert not any("duckdb" in text.lower() for text in before.values())


# --- A failing fixture stops publication -----------------------------------------------------


def test_given_a_bad_segment_when_run_then_check_fires_and_nothing_is_published(
    root: Path,
) -> None:
    edit_csv(root, "core/customers.csv", lambda rows: rows[0].update(segment="gold"))
    report, engine = run(root, "attrition_signals")
    assert report.status == BLOCKED
    assert report.exit_code == 4
    assert checks(report)["customer_profile.segment.accepted_values"] == "failed"
    assert published_tables(engine, "prd_customer_intel") == []
    assert published_tables(engine, "wap_customer_intel") != []  # staging left for inspection
    downstream = next(p for p in report.products if p.product == "attrition_signals")
    assert downstream.status == "not_run"
    assert any(i.rule == "RUNTIME007" for i in report.all_issues)
    assert published_tables(engine, "prd_attrition_signals") == []


def test_given_several_failures_when_run_then_all_are_reported(root: Path) -> None:
    def rows(r):
        r[0]["segment"] = "gold"
        r.append(dict(r[1], customer_id="C002"))

    edit_csv(root, "core/customers.csv", rows)
    report, _ = run(root)
    failed = {k for k, v in checks(report).items() if v == "failed"}
    assert {"customer_profile.segment.accepted_values", "customer_profile.grain"} <= failed


# --- Every generated check kind can fire -----------------------------------------------------


def _min_rows(root: Path) -> None:
    edit_csv(
        root,
        "core/customers.csv",
        lambda rows: [r.update(closed_at="2025-01-01 00:00:00") for r in rows],
    )


def _grain(root: Path) -> None:
    edit_csv(root, "core/customers.csv", lambda rows: rows.append(dict(rows[0])))


def _not_null(root: Path) -> None:
    yaml_edit(
        root,
        "catalogs/core.yaml",
        lambda doc: doc["tables"]["accounts"]["columns"][3].update(nullable=True),
    )
    edit_csv(root, "core/accounts.csv", lambda rows: rows[0].update(product_type=""))


def _accepted_values(root: Path) -> None:
    edit_csv(root, "core/customers.csv", lambda rows: rows[0].update(segment="gold"))


def _range(root: Path) -> None:
    edit_csv(root, "core/accounts.csv", lambda rows: rows[2].update(current_balance="-850.25"))


def _custom(root: Path) -> None:
    yaml_edit(
        root,
        f"{CI}/contract.yaml",
        lambda doc: doc["outputs"]["customer_profile"]["checks"][0].update(severity="error"),
    )


def _freshness(root: Path) -> None:
    edit_csv(
        root,
        "digital/sessions.csv",
        lambda rows: [r.update(started_at="2025-05-01 08:00:00") for r in rows],
    )


def _references(root: Path) -> None:
    # Undo the demo fix to reintroduce the defect: closed customers leak into product_holdings.
    sub(
        root,
        f"{CI}/models/product_holdings.sql",
        "  AND customer_id IN (SELECT customer_id FROM customer_profile)\n",
        "",
    )


CASES = {
    "row_count": (_min_rows, "customer_profile.min_rows"),
    "unique_grain": (_grain, "customer_profile.grain"),
    "not_null": (_not_null, "product_holdings.product_type.not_null"),
    "accepted_values": (_accepted_values, "customer_profile.segment.accepted_values"),
    "range": (_range, "customer_profile.card_utilization.range"),
    "references": (_references, "product_holdings.customer_id.references"),
    "custom": (_custom, "customer_profile.credit_within_limit_sanity"),
    "freshness": (_freshness, "sla.freshness.digital.sessions"),
}


@pytest.mark.parametrize("kind", sorted(CASES))
def test_given_bad_data_when_run_then_each_check_kind_fires(root: Path, kind: str) -> None:
    mutate, check_id = CASES[kind]
    mutate(root)
    report, engine = run(root)
    assert checks(report)[check_id] == "failed"
    assert kind in failed_kinds(report)
    assert report.status == BLOCKED
    assert report.exit_code == 4
    assert published_tables(engine, "prd_customer_intel") == []


def test_given_the_generated_bundle_when_checked_then_every_kind_is_covered_by_a_case(
    root: Path,
) -> None:
    project = load(root)
    kinds = {
        c.kind
        for name in project.products
        for c in compile_product(project, ProjectAnalysis(project), name, "ci").checks
    }
    assert kinds == set(CASES)


# --- The demo defect -------------------------------------------------------------------------


def test_given_a_closed_customer_with_an_open_account_when_run_then_holdings_stays_referential(
    root: Path,
) -> None:
    """C005 closed their relationship but kept a savings account open."""
    report, engine = run(root)
    assert checks(report)["product_holdings.customer_id.references"] == "passed"
    held = engine.execute(
        'SELECT DISTINCT customer_id FROM "lake_ci"."prd_customer_intel"."product_holdings"'
    )
    assert "C005" not in {r[0] for r in held}


# --- Not a free pass -------------------------------------------------------------------------


def test_given_a_missing_fixture_when_run_then_it_fails_and_runs_nothing(root: Path) -> None:
    (root / "fixtures/payments/transactions.csv").unlink()
    report, _ = run(root)
    assert report.status == FAILED
    assert report.exit_code == 1
    assert [i.rule for i in report.issues] == ["RUNTIME002"]
    assert report.products == []


def test_given_a_null_in_a_not_null_column_when_run_then_the_fixture_is_rejected(
    root: Path,
) -> None:
    edit_csv(root, "core/customers.csv", lambda rows: rows[0].update(onboarded_at=""))
    report, _ = run(root)
    assert [i.rule for i in report.issues] == ["RUNTIME005"]
    assert "NOT NULL" in report.issues[0].message


def test_given_an_unknown_fixture_column_when_run_then_it_is_rejected(root: Path) -> None:
    (root / "fixtures/core/customers.csv").write_text("customer_id,nope\nC001,x\n")
    report, _ = run(root)
    assert [i.rule for i in report.issues] == ["RUNTIME005"]


def test_given_a_check_the_engine_cannot_run_when_run_then_it_counts_as_failure(
    root: Path,
) -> None:
    yaml_edit(
        root,
        f"{CI}/contract.yaml",
        lambda doc: doc["outputs"]["customer_profile"]["checks"].append(
            {
                "name": "broken",
                "description": "A check that cannot run",
                "severity": "warning",
                "sql": "SELECT no_such_column FROM customer_profile",
            }
        ),
    )
    report, engine = run(root)
    assert checks(report)["customer_profile.broken"] == "error"
    assert report.status == FAILED
    assert any(i.rule == "RUNTIME006" for i in report.all_issues)
    assert published_tables(engine, "prd_customer_intel") == []


def test_given_an_unfaithful_statement_when_transpiled_then_it_is_refused() -> None:
    with pytest.raises(TranspileError):
        transpile("CREATE TABLE a.b (x INTEGER) WITH (retention_days = 7)", "duckdb")
    with pytest.raises(TranspileError):
        transpile("SELECT FROM WHERE (", "duckdb")


def test_given_iceberg_properties_when_transpiled_then_they_are_dropped_with_a_note() -> None:
    sql, notes = transpile(
        "CREATE TABLE a.b (x INTEGER) WITH (format = 'PARQUET', partitioning = ARRAY['x'])",
        "duckdb",
    )
    assert "PARQUET" not in sql
    assert "partitioning" not in sql.lower()
    assert notes
    assert "Iceberg" in notes[0]


def test_given_comment_statements_when_transpiled_then_they_survive() -> None:
    sql, _ = transpile('COMMENT ON TABLE "c"."s"."t" IS \'hello\'', "duckdb")
    assert sql.startswith("COMMENT ON TABLE")


def test_given_no_duckdb_package_when_creating_the_engine_then_the_message_is_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "duckdb", None)
    with pytest.raises(RuntimeUnavailableError, match=r"uv sync --extra runtime"):
        create_engine("duckdb")


# --- The gate --------------------------------------------------------------------------------


def gate_run(root: Path, product: str = "customer_intel"):
    yaml_edit(root, "factory.yaml", lambda d: d["pipeline"].pop("profiles"))
    return run_pipeline(
        load(root),
        [product],
        only_gates={"codegen.verify", "runtime.duckdb"},
    )


def test_given_good_fixtures_when_the_gate_runs_then_it_passes(root: Path) -> None:
    result = next(r for r in gate_run(root).results if r.gate_id == "runtime.duckdb")
    assert result.status.value == "passed", result.findings
    assert result.metrics["published"] is True


def test_given_a_missing_fixture_when_the_gate_runs_then_it_is_a_finding(root: Path) -> None:
    (root / "fixtures/servicing/raw_cases.csv").unlink()
    result = next(r for r in gate_run(root).results if r.gate_id == "runtime.duckdb")
    assert result.status.value == "failed"
    assert [f.rule for f in result.findings] == ["RUNTIME002"]


def test_given_a_failing_check_when_the_gate_runs_then_it_fails_with_the_rule(root: Path) -> None:
    _accepted_values(root)
    result = next(r for r in gate_run(root).results if r.gate_id == "runtime.duckdb")
    assert result.status.value == "failed"
    assert any(f.rule == "RUNTIME004" for f in result.findings)


def test_given_the_demo_when_listing_plugins_then_the_gate_and_rules_are_documented(
    chdir_root: Path,
) -> None:
    for rule in ("RUNTIME001", "RUNTIME002", "RUNTIME003", "RUNTIME004", "RUNTIME005"):
        assert rule in load(chdir_root).registry.rule_docs


# --- CLI -------------------------------------------------------------------------------------


def test_given_good_fixtures_when_dpf_test_then_exit_zero_with_json(chdir_root: Path) -> None:
    result = cli.invoke(app, ["test", "attrition_signals", "--json"])
    assert result.exit_code == 0, result.output
    document = json.loads(result.output)
    assert document["status"] == "published"
    assert document["exit_code"] == 0
    assert [p["product"] for p in document["products"]] == ["customer_intel", "attrition_signals"]
    assert all(p["published"] for p in document["products"])


def test_given_a_failing_check_when_dpf_test_then_exit_four_and_no_publish(
    chdir_root: Path,
) -> None:
    _accepted_values(chdir_root)
    result = cli.invoke(app, ["test", "customer_intel", "--json"])
    assert result.exit_code == 4, result.output
    document = json.loads(result.output)
    assert document["status"] == "blocked"
    assert document["products"][0]["published"] is False
    text = cli.invoke(app, ["test", "customer_intel"])
    assert text.exit_code == 4
    assert "Not published" in text.output
    assert "RUNTIME004" in text.output


def test_given_a_missing_fixture_when_dpf_test_then_exit_one(chdir_root: Path) -> None:
    (chdir_root / "fixtures/digital/sessions.csv").unlink()
    result = cli.invoke(app, ["test", "customer_intel"])
    assert result.exit_code == 1
    assert "RUNTIME002" in result.output


def test_given_no_product_when_dpf_test_then_every_product_runs(chdir_root: Path) -> None:
    result = cli.invoke(app, ["test", "--json"])
    assert result.exit_code == 0, result.output
    assert [d["product"] for d in json.loads(result.output)] == [
        "customer_intel",
        "attrition_signals",
    ]


def test_given_a_failing_check_when_dpf_test_runs_every_product_then_exit_four(
    chdir_root: Path,
) -> None:
    _accepted_values(chdir_root)
    assert cli.invoke(app, ["test"]).exit_code == 4


def test_given_an_unknown_product_when_dpf_test_then_usage_error(chdir_root: Path) -> None:
    assert cli.invoke(app, ["test", "nope"]).exit_code != 0


def test_given_no_duckdb_when_dpf_test_then_it_says_how_to_install(
    chdir_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "duckdb", None)
    from dpf.cli import main

    monkeypatch.setattr(sys, "argv", ["dpf", "test", "customer_intel"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2


def test_given_the_attrition_product_when_run_alone_then_it_uses_the_upstream_dependency(
    root: Path,
) -> None:
    _accepted_values(root)  # upstream customer_intel breaks, so attrition cannot publish either
    report, _ = run(root, "attrition_signals")
    assert [p.status for p in report.products] == ["blocked", "not_run"]
