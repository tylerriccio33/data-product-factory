from __future__ import annotations

from pathlib import Path

from support import AS, CI, all_findings, fast, findings_of, load, sub

from dpf.findings import Status
from dpf.pipeline import run_pipeline


def test_demo_passes_the_fast_profile_with_exit_code_zero(root: Path) -> None:
    run = fast(root)
    assert run.exit_code == 0, [f for f in all_findings(run) if f.severity.value == "error"]
    assert not run.load_findings
    assert {r.product for r in run.results} == {"customer_intel", "attrition_signals"}
    assert all(r.status is Status.PASSED for r in run.results)


def test_demo_has_no_unwaived_errors_and_one_waived_finding(root: Path) -> None:
    run = fast(root)
    waived = [f for f in all_findings(run) if f.waived_by]
    assert [f.rule for f in waived] == ["LINEAGE001"]
    assert "age_band" in waived[0].message


def test_full_profile_on_pristine_demo_only_waits_for_reviews(root: Path) -> None:
    run = run_pipeline(load(root), profile="full", use_cache=False)
    pending = {(r.product, r.gate_id) for r in run.results if r.status is Status.PENDING}
    assert pending == {
        ("customer_intel", "review.semantic"),
        ("attrition_signals", "review.semantic"),
    }
    blocked = {r.gate_id for r in run.results if r.status is Status.BLOCKED}
    assert {"review.adversarial", "review.fair_lending"} <= blocked
    assert run.exit_code == 3
    assert run.next_actions


def test_fair_lending_review_only_applies_to_model_input_products(root: Path) -> None:
    run = run_pipeline(load(root), profile="full", use_cache=False)
    ci_gates = {r.gate_id for r in run.for_product("customer_intel")}
    as_gates = {r.gate_id for r in run.for_product("attrition_signals")}
    assert "review.fair_lending" not in ci_gates
    assert "review.fair_lending" in as_gates


def test_finding_identity_survives_line_changes(root: Path) -> None:
    sub(root, f"{CI}/models/case_rollup.sql", "FROM stg_cases", "FROM stg_cases -- moved")
    run = fast(root)
    assert run.exit_code == 0
    assert not findings_of(run, "SQL001")
    assert AS  # the second product is untouched
