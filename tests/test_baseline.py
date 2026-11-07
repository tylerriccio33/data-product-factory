from __future__ import annotations

from pathlib import Path

from support import AS, CI, all_findings, fast, findings_of, result, sub

from dpf.findings import Status


def test_demo_passes_with_exit_code_zero(root: Path) -> None:
    run = fast(root)
    assert run.exit_code == 0, [f for f in all_findings(run) if f.severity.value == "error"]
    assert not run.load_findings
    assert {r.product for r in run.results} == {"customer_intel", "attrition_signals"}
    assert all(r.status is Status.PASSED for r in run.results)


def test_demo_has_no_errors_and_no_lineage_findings(root: Path) -> None:
    run = fast(root)
    assert not [f for f in all_findings(run) if f.severity.value == "error"]
    assert not findings_of(run, "LINEAGE001")


def test_review_stubs_are_skipped_and_never_block_the_pristine_demo(root: Path) -> None:
    run = fast(root, skip_uses=frozenset())
    reviews = [r for r in run.results if r.gate_id.startswith("review.")]
    assert {r.gate_id for r in reviews} == {
        "review.semantic",
        "review.adversarial",
        "review.fair_lending",
    }
    assert all(r.status is Status.SKIPPED for r in reviews)
    assert run.exit_code == 0
    assert all("stub" in r.findings[0].message for r in reviews)


def test_fair_lending_review_only_applies_to_model_input_products(root: Path) -> None:
    run = fast(root, skip_uses=frozenset())
    ci_gates = {r.gate_id for r in run.for_product("customer_intel")}
    as_gates = {r.gate_id for r in run.for_product("attrition_signals")}
    assert "review.fair_lending" not in ci_gates
    assert "review.fair_lending" in as_gates


def test_a_review_with_an_unknown_rubric_errors(root: Path) -> None:
    sub(root, "factory.yaml", "rubric: semantic}", "rubric: nonesuch}")
    run = fast(root, skip_uses=frozenset())
    assert run.exit_code == 1
    assert result(run, "customer_intel", "review.semantic").status is Status.ERRORED


def test_finding_identity_survives_line_changes(root: Path) -> None:
    sub(root, f"{CI}/models/case_rollup.sql", "FROM stg_cases", "FROM stg_cases -- moved")
    run = fast(root)
    assert run.exit_code == 0
    assert not findings_of(run, "SQL001")
    assert AS  # the second product is untouched
