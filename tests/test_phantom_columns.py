"""A column that does not exist must be reported, however it is written. Analysis failures are
findings, never a silent pass (the qualified `p.no_such_column` used to pass `dpf lint`)."""

from __future__ import annotations

from pathlib import Path

import pytest
from support import AS, CI, add_model
from typer.testing import CliRunner

runner = CliRunner()

ACCOUNTS = "source.core.accounts"
CUSTOMERS = "source.core.customers"

CASES = {
    "source alias in SELECT": (CI, f"SELECT c.no_such_column AS bogus FROM {CUSTOMERS} AS c"),
    "source alias in WHERE": (
        CI,
        f"SELECT c.customer_id FROM {CUSTOMERS} AS c WHERE c.no_such_column = 1",
    ),
    "source alias in JOIN ON": (
        CI,
        f"SELECT c.customer_id FROM {CUSTOMERS} AS c "
        f"JOIN {ACCOUNTS} AS a ON a.customer_id = c.no_such_column",
    ),
    "source alias in GROUP BY": (
        CI,
        f"SELECT c.customer_id FROM {CUSTOMERS} AS c GROUP BY c.customer_id, c.no_such_column",
    ),
    "product alias": (
        AS,
        "SELECT p.no_such_column AS bogus FROM product.customer_intel.customer_profile AS p",
    ),
    "sibling model alias": (CI, "SELECT s.no_such_column AS bogus FROM case_rollup AS s"),
    "CTE alias": (
        CI,
        f"WITH t AS (SELECT customer_id FROM {CUSTOMERS}) SELECT t.no_such_column AS bogus FROM t",
    ),
    "unknown table alias": (CI, f"SELECT q.x AS bogus FROM {CUSTOMERS} AS c"),
    "unqualified": (CI, f"SELECT no_such_column AS bogus FROM {CUSTOMERS} AS c"),
}


def lint_json(root: Path, product: str):
    from dpf.pipeline import LINT_SKIPS, run_pipeline
    from dpf.project import load_project

    run = run_pipeline(load_project(root), [product], skip_kinds=LINT_SKIPS)
    findings = [f.model_dump(mode="json") for r in run.results for f in r.findings]
    return run.exit_code, findings


@pytest.mark.parametrize(("where", "sql"), list(CASES.values()), ids=list(CASES))
def test_given_an_unknown_column_when_linting_then_sql010_fails_the_run(
    chdir_root: Path, where: str, sql: str
) -> None:
    add_model(chdir_root, where, "probe", sql)
    code, findings = lint_json(chdir_root, where.rsplit("/", 1)[-1])
    assert code == 1
    sql010 = [f for f in findings if f["rule"] == "SQL010"]
    assert sql010, [f["rule"] for f in findings]
    assert sql010[0]["file"].endswith("models/probe.sql")
    assert sql010[0]["line"] == 1


def test_given_a_phantom_column_when_fixed_then_semantic_rules_run_again(
    chdir_root: Path,
) -> None:
    query = (
        "SELECT c.customer_id, {column} AS bogus\n"
        f"FROM {CUSTOMERS} AS c\n"
        f"LEFT JOIN {ACCOUNTS} AS a ON a.customer_id = c.customer_id\n"
        "WHERE a.status = 'open'"
    )
    add_model(chdir_root, CI, "probe", query.format(column="c.no_such_column"))
    _, before = lint_json(chdir_root, "customer_intel")
    assert "SQL010" in {f["rule"] for f in before}
    add_model(chdir_root, CI, "probe", query.format(column="c.state"))
    _, after = lint_json(chdir_root, "customer_intel")
    rules = {f["rule"] for f in after}
    assert "SQL010" not in rules
    assert "SEM001" in rules


def test_given_a_model_that_cannot_be_analyzed_when_linting_then_it_is_an_error(
    chdir_root: Path,
) -> None:
    add_model(chdir_root, CI, "probe", f"SELECT a.x FROM {CUSTOMERS} AS a, {ACCOUNTS} AS b")
    code, findings = lint_json(chdir_root, "customer_intel")
    assert code == 1
    assert {f["rule"] for f in findings} & {"SQL010", "SQL011"}
