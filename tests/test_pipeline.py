from __future__ import annotations

from pathlib import Path

from support import (
    AS,
    CI,
    add_model,
    all_findings,
    fast,
    findings_of,
    load,
    result,
    sub,
    yaml_edit,
)

from dpf.findings import Finding, Severity, Status
from dpf.pipeline import run_pipeline


def test_the_consumers_gate_runs_once_per_product(root: Path) -> None:
    run = run_pipeline(load(root))
    assert len([r for r in run.results if r.gate_id == "contract.consumers"]) == 2
    assert run.exit_code == 0


def test_a_failed_need_blocks_dependents_but_not_independent_gates(root: Path) -> None:
    add_model(root, CI, "broken", "SELECT (1 +")
    run = fast(root, products=["customer_intel"])
    assert result(run, "customer_intel", "sql.lint").status is Status.FAILED
    for blocked in ("contract.schema", "codegen.verify", "lineage.policy", "grain.proof"):
        gate = result(run, "customer_intel", blocked)
        assert gate.status is Status.BLOCKED
        assert gate.findings[0].rule == "GATE001"
    assert result(run, "customer_intel", "sla.budget").status is Status.PASSED
    assert run.exit_code == 1


def test_a_plugin_gate_runs_even_when_a_builtin_fails(root: Path) -> None:
    add_model(root, CI, "broken", "SELECT (1 +")
    run = fast(root, products=["customer_intel"])
    assert result(run, "customer_intel", "bank.money_is_decimal").status is Status.PASSED


def test_only_gates_restricts_the_run(root: Path) -> None:
    run = fast(root, only_gates={"sla.budget"})
    assert {r.gate_id for r in run.results} == {"sla.budget"}


def test_products_argument_restricts_the_run_but_keeps_build_order(root: Path) -> None:
    assert {r.product for r in fast(root, products=["attrition_signals"]).results} == {
        "attrition_signals"
    }
    order = [r.product for r in fast(root).results]
    assert order.index("customer_intel") < order.index("attrition_signals")


# --- Severity -----------------------------------------------------------------------


def test_a_downgraded_classification_fails_and_has_no_escape_hatch(root: Path) -> None:
    sub(
        root,
        f"{CI}/contract.yaml",
        "classification: pii\n    - name: tenure_days",
        "classification: confidential\n    - name: tenure_days",
    )
    run = fast(root)
    assert result(run, "customer_intel", "lineage.policy").status is Status.FAILED
    assert run.exit_code == 1


def test_severity_override_can_promote_a_warning_to_a_failure(root: Path) -> None:
    yaml_edit(
        root,
        "factory.yaml",
        lambda d: d.__setitem__("severity", {"SQL007": "error"}),
    )
    yaml_edit(
        root,
        f"{AS}/product.yaml",
        lambda d: d["consumes"]["sources"].append("core.customers"),
    )
    run = fast(root)
    lint = result(run, "attrition_signals", "sql.lint")
    assert lint.status is Status.FAILED
    assert findings_of(run, "SQL007")[0].severity is Severity.ERROR


def test_without_the_override_the_same_warning_passes(root: Path) -> None:
    yaml_edit(
        root,
        f"{AS}/product.yaml",
        lambda d: d["consumes"]["sources"].append("core.customers"),
    )
    run = fast(root)
    assert findings_of(run, "SQL007")[0].severity is Severity.WARNING
    assert run.exit_code == 0


def test_severity_override_can_demote_an_error(root: Path) -> None:
    add_model(
        root,
        CI,
        "eqnull",
        "SELECT customer_id\nFROM source.core.customers\nWHERE closed_at = NULL\n",
    )
    yaml_edit(
        root,
        "factory.yaml",
        lambda d: d.__setitem__("severity", {"SEM005": "warning"}),
    )
    run = fast(root)
    assert findings_of(run, "SEM005")[0].severity is Severity.WARNING
    assert run.exit_code == 0


def test_severity_changes_apply_without_rerunning_the_gate(root: Path) -> None:
    add_model(
        root,
        CI,
        "eqnull",
        "SELECT customer_id\nFROM source.core.customers\nWHERE closed_at = NULL\n",
    )
    project = load(root)
    assert run_pipeline(project).exit_code == 1
    yaml_edit(
        root,
        "factory.yaml",
        lambda d: d.__setitem__("severity", {"SEM005": "warning"}),
    )
    second = run_pipeline(load(root))
    assert second.exit_code == 0


# --- Exit codes -----------------------------------------------------------------------------------


def test_review_stubs_never_change_the_exit_code(root: Path) -> None:
    run = run_pipeline(load(root))
    assert run.exit_code == 0
    assert result(run, "customer_intel", "review.semantic").status is Status.SKIPPED
    assert not [f for f in all_findings(run) if f.severity is Severity.ERROR]


def test_given_lint_skips_when_run_then_runtime_and_review_gates_are_left_out(root: Path) -> None:
    run = fast(root)
    gates = {r.gate_id for r in run.results}
    assert gates.isdisjoint({"runtime.duckdb", "review.semantic"})
    assert {"sql.lint", "bank.money_is_decimal", "bank.owner_directory"} <= gates


def test_blocked_without_a_cause_is_still_not_success(root: Path) -> None:
    from dpf.findings import GateKind, GateResult
    from dpf.pipeline import PipelineRun

    blocked = GateResult(
        gate_id="g", plugin="p", kind=GateKind.DETERMINISTIC, product="p", status=Status.BLOCKED
    )
    assert PipelineRun(results=[blocked]).exit_code == 1
    assert (
        PipelineRun(
            load_findings=[Finding(rule="LOAD001", severity=Severity.ERROR, message="x")]
        ).exit_code
        == 1
    )
    assert PipelineRun().exit_code == 0
