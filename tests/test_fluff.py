"""The sql.fluff gate: sqlfluff style findings on authored models, mapped onto dpf findings."""

from __future__ import annotations

from pathlib import Path

from support import CI, add_model, fast, findings_of, result, sub, write

from dpf.findings import Severity, Status
from dpf.gates.fluff import FluffConfig, build_config, fix_sql, lint_sql

PRODUCT = "customer_intel"


def _gate(run, product: str = PRODUCT):
    return result(run, product, "sql.fluff")


def test_given_the_demo_when_checked_then_the_gate_runs_and_is_clean(root: Path) -> None:
    run = fast(root)
    assert _gate(run).status is Status.PASSED
    assert _gate(run, "attrition_signals").status is Status.PASSED


def test_given_a_style_violation_when_checked_then_it_reports_rule_file_line_and_column(
    root: Path,
) -> None:
    path = f"{CI}/models/case_rollup.sql"
    sub(root, path, "FROM stg_cases", "FROM  stg_cases")
    fired = findings_of(fast(root), "FLUFF.LT01")
    assert len(fired) == 1
    finding = fired[0]
    assert finding.file == path
    assert finding.severity is Severity.ERROR
    assert finding.line is not None
    assert (root / path).read_text().splitlines()[finding.line - 1].startswith("FROM  stg_cases")
    assert finding.column == 5
    assert "case_rollup" in finding.message


def test_given_an_unparseable_model_when_checked_then_the_parse_failure_is_its_own_finding(
    root: Path,
) -> None:
    add_model(root, CI, "broken", "SELECT (1 +\n")
    run = fast(root)
    parse = findings_of(run, "FLUFF.PRS")
    assert [f.file for f in parse] == [f"{CI}/models/broken.sql"]
    assert "cannot parse" in parse[0].message
    assert _gate(run).status is Status.FAILED


def test_given_logical_names_and_dpf_as_of_when_linted_then_the_parser_accepts_them(
    root: Path,
) -> None:
    sql = (
        "SELECT a.x\nFROM source.core.accounts AS a\n"
        "INNER JOIN product.customer_intel.customer_profile AS p ON a.x = p.x\n"
        "WHERE a.t < dpf_as_of()\n"
    )
    config = build_config(root, FluffConfig())
    assert lint_sql(config, sql, "m.sql") == []


def test_given_a_waiver_when_a_style_finding_fires_then_it_is_waived_and_the_gate_passes(
    root: Path,
) -> None:
    sub(root, f"{CI}/models/case_rollup.sql", "FROM stg_cases", "FROM  stg_cases")
    waivers = (root / CI / "waivers.yaml").read_text()
    write(
        root,
        f"{CI}/waivers.yaml",
        waivers
        + "- rule: FLUFF.LT01\n  match: case_rollup\n  reason: Legacy spacing kept for a diff.\n"
        "  owner: someone@examplebank.test\n  expires: 2030-01-01\n",
    )
    run = fast(root)
    assert _gate(run).status is Status.PASSED
    assert findings_of(run, "FLUFF.LT01")[0].waived_by


def test_given_a_severity_override_when_a_style_finding_fires_then_it_only_warns(
    root: Path,
) -> None:
    import yaml

    sub(root, f"{CI}/models/case_rollup.sql", "FROM stg_cases", "FROM  stg_cases")
    document = yaml.safe_load((root / "factory.yaml").read_text())
    gates = document["pipeline"]["stages"][0]["gates"]
    next(g for g in gates if g["uses"] == "sql.fluff")["severity"] = {"FLUFF.LT01": "warning"}
    write(root, "factory.yaml", yaml.safe_dump(document, sort_keys=False))
    run = fast(root)
    assert findings_of(run, "FLUFF.LT01")[0].severity is Severity.WARNING
    assert _gate(run).status is Status.PASSED


def test_given_a_project_sqlfluff_when_it_sets_a_rule_then_the_gate_honours_it(
    root: Path,
) -> None:
    write(root, ".sqlfluff", "[sqlfluff]\nmax_line_length = 20\n")
    assert findings_of(fast(root), "FLUFF.LT05")


def test_given_a_violation_when_autofixed_then_the_model_is_clean_and_semantics_hold(
    root: Path,
) -> None:
    import sqlglot

    sql = "select  customer_id,COUNT(*) as n from source.core.accounts group by customer_id\n"
    config = build_config(root, FluffConfig())
    fixed = fix_sql(config, sql, "m.sql")
    assert lint_sql(config, fixed, "m.sql") == []
    assert sqlglot.parse_one(sql, dialect="trino") == sqlglot.parse_one(fixed, dialect="trino")


def test_given_dpf_rules_that_overlap_when_linting_then_sqlfluff_stays_out_of_their_way(
    root: Path,
) -> None:
    sql = "SELECT\n  a.x\nFROM source.core.accounts AS a\nWHERE a.x = NULL\n"
    config = build_config(root, FluffConfig())
    assert not [v for v in lint_sql(config, sql, "m.sql") if v.rule_code() == "CV05"]
    run = fast(root)
    assert not findings_of(run, "FLUFF.RF01")
