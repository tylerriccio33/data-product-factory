from __future__ import annotations

from datetime import date, timedelta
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
    write,
    yaml_edit,
)

from dpf.findings import Finding, Severity, Status
from dpf.pipeline import run_pipeline


def test_second_run_replays_deterministic_gates_from_the_cache(root: Path) -> None:
    project = load(root)
    first = run_pipeline(project, profile="fast")
    second = run_pipeline(project, profile="fast")
    assert not any(r.cached for r in first.results)
    consumers = [r for r in first.results if r.gate_id == "contract.consumers"]
    assert len(consumers) == 2, "a project-scoped gate must run once per product, not be shared"
    cacheable = [r for r in second.results if r.gate_id != "contract.immutable"]
    assert cacheable
    assert all(r.cached for r in cacheable)
    assert [r.status for r in first.results] == [r.status for r in second.results]
    assert first.exit_code == second.exit_code == 0


def test_cache_can_be_disabled(root: Path) -> None:
    project = load(root)
    run_pipeline(project, profile="fast")
    assert not any(r.cached for r in run_pipeline(project, profile="fast", use_cache=False).results)


def test_editing_a_product_misses_the_cache_for_that_product_only(root: Path) -> None:
    run_pipeline(load(root), profile="fast")
    sub(root, f"{AS}/docs/README.md", "## Purpose", "## Purpose\n")
    run = run_pipeline(load(root), profile="fast")
    lint = result(run, "attrition_signals", "sql.lint")
    assert not lint.cached
    assert result(run, "customer_intel", "sql.lint").cached


def test_editing_an_upstream_product_invalidates_downstream_closure_gates(root: Path) -> None:
    run_pipeline(load(root), profile="fast")
    sub(root, f"{CI}/docs/README.md", "## Purpose", "## Purpose\n")
    run = run_pipeline(load(root), profile="fast")
    assert not result(run, "customer_intel", "sql.lint").cached
    assert not result(run, "attrition_signals", "sql.lint").cached


def test_editing_a_source_catalog_invalidates_the_cache(root: Path) -> None:
    run_pipeline(load(root), profile="fast")
    sub(root, "catalogs/core.yaml", "freshness_sla: 24h", "freshness_sla: 23h", count=2)
    run = run_pipeline(load(root), profile="fast")
    assert not result(run, "customer_intel", "sql.lint").cached


def test_changing_gate_config_invalidates_only_that_gate(root: Path) -> None:
    run_pipeline(load(root), profile="fast")
    yaml_edit(
        root,
        "factory.yaml",
        lambda d: d["pipeline"]["stages"][0]["gates"][6]["with"].update(min_use_cases=1),
    )
    run = run_pipeline(load(root), profile="fast")
    assert not result(run, "customer_intel", "docs.coverage").cached
    assert result(run, "customer_intel", "sql.lint").cached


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


def test_a_failed_stage_blocks_the_next_stage(root: Path) -> None:
    add_model(root, CI, "broken", "SELECT (1 +")
    run = fast(root, products=["customer_intel"])
    policy = [r for r in run.for_product("customer_intel") if r.stage == "policy"]
    assert policy
    assert all(r.status is Status.BLOCKED for r in policy)


def test_continue_on_failure_lets_the_next_stage_run(root: Path) -> None:
    add_model(root, CI, "broken", "SELECT (1 +")
    yaml_edit(
        root,
        "factory.yaml",
        lambda d: d["pipeline"]["stages"][0].update(continue_on_failure=True),
    )
    run = fast(root, products=["customer_intel"])
    assert result(run, "customer_intel", "bank.money_is_decimal").status is Status.PASSED


def test_allow_failure_downgrades_errors_to_warnings(root: Path) -> None:
    add_model(
        root,
        CI,
        "eqnull",
        "SELECT customer_id\nFROM source.core.customers\nWHERE closed_at = NULL\n",
    )
    yaml_edit(
        root,
        "factory.yaml",
        lambda d: d["pipeline"]["stages"][0]["gates"][0].update(allow_failure=True),
    )
    run = fast(root, products=["customer_intel"])
    gate = result(run, "customer_intel", "sql.lint")
    assert gate.status is Status.PASSED
    assert any(f.rule == "SEM005" and f.severity is Severity.WARNING for f in gate.findings)
    assert run.exit_code == 0


def test_gate_filters_by_product_and_tag(root: Path) -> None:
    yaml_edit(
        root,
        "factory.yaml",
        lambda d: d["pipeline"]["stages"][0]["gates"][5].update(products=["attrition_signals"]),
    )
    run = fast(root)
    assert [r.product for r in run.results if r.gate_id == "sla.budget"] == ["attrition_signals"]


def test_only_gates_restricts_the_run(root: Path) -> None:
    run = fast(root, only_gates={"sla.budget"})
    assert {r.gate_id for r in run.results} == {"sla.budget"}


def test_products_argument_restricts_the_run_but_keeps_build_order(root: Path) -> None:
    assert {r.product for r in fast(root, products=["attrition_signals"]).results} == {
        "attrition_signals"
    }
    order = [r.product for r in fast(root).results]
    assert order.index("customer_intel") < order.index("attrition_signals")


# --- Waivers and severity -----------------------------------------------------------------------


def test_waiver_marks_the_finding_and_lets_the_gate_pass(root: Path) -> None:
    run = fast(root)
    lineage = result(run, "customer_intel", "lineage.policy")
    assert lineage.status is Status.PASSED
    assert [f.rule for f in lineage.findings] == ["LINEAGE001"]
    assert "privacy-office@examplebank.test" in (lineage.findings[0].waived_by or "")


def test_removing_the_waiver_makes_the_finding_fail(root: Path) -> None:
    (root / CI / "waivers.yaml").unlink()
    run = fast(root)
    assert result(run, "customer_intel", "lineage.policy").status is Status.FAILED
    assert run.exit_code == 1


def test_an_expired_waiver_fails_with_waiver001_and_stops_waiving(root: Path) -> None:
    sub(root, f"{CI}/waivers.yaml", "expires: 2030-01-01", "expires: 2020-01-01")
    run = fast(root)
    assert findings_of(run, "WAIVER001")
    assert result(run, "customer_intel", "waivers").status is Status.FAILED
    lineage = result(run, "customer_intel", "lineage.policy")
    assert lineage.status is Status.FAILED
    assert all(f.waived_by is None for f in lineage.findings)
    assert run.exit_code == 1


def test_a_waiver_expiring_today_still_applies(root: Path) -> None:
    sub(root, f"{CI}/waivers.yaml", "expires: 2030-01-01", f"expires: {date.today()}")
    assert fast(root).exit_code == 0


def test_a_waiver_expiring_yesterday_does_not_apply(root: Path) -> None:
    yesterday = date.today() - timedelta(days=1)
    sub(root, f"{CI}/waivers.yaml", "expires: 2030-01-01", f"expires: {yesterday}")
    assert fast(root).exit_code == 1


def test_waiver_match_narrows_what_it_covers(root: Path) -> None:
    sub(
        root,
        f"{CI}/waivers.yaml",
        "match: customer_profile.age_band",
        "match: customer_profile.email",
    )
    assert fast(root).exit_code == 1


def test_a_waiver_for_another_rule_does_not_hide_a_finding(root: Path) -> None:
    sub(root, f"{CI}/waivers.yaml", "rule: LINEAGE001", "rule: LINEAGE002")
    assert fast(root).exit_code == 1


def test_unused_waivers_are_audited_only_in_the_full_profile(root: Path) -> None:
    write(
        root,
        f"{AS}/waivers.yaml",
        "- rule: SEM001\n  match: nothing\n  reason: Waiving a rule that never fires.\n"
        "  owner: someone@examplebank.test\n  expires: 2030-01-01\n",
    )
    assert not findings_of(fast(root), "WAIVER002")
    full = run_pipeline(load(root), profile="full", use_cache=False)
    unused = findings_of(full, "WAIVER002")
    assert [f.severity for f in unused] == [Severity.WARNING]


def test_severity_override_can_promote_a_warning_to_a_failure(root: Path) -> None:
    yaml_edit(
        root,
        "factory.yaml",
        lambda d: d["pipeline"]["stages"][0]["gates"][0].update(severity={"SQL007": "error"}),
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
        lambda d: d["pipeline"]["stages"][0]["gates"][0].update(severity={"SEM005": "warning"}),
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
    assert run_pipeline(project, profile="fast").exit_code == 1
    yaml_edit(
        root,
        "factory.yaml",
        lambda d: d["pipeline"]["stages"][0]["gates"][0].update(severity={"SEM005": "warning"}),
    )
    second = run_pipeline(load(root), profile="fast")
    assert second.exit_code == 0


# --- Exit codes -----------------------------------------------------------------------------------


def test_exit_code_is_three_when_only_reviews_are_pending(root: Path) -> None:
    run = run_pipeline(load(root), profile="full", use_cache=False)
    assert run.exit_code == 3
    assert all(r.status in {Status.PASSED, Status.PENDING, Status.BLOCKED} for r in run.results)
    assert not [f for f in all_findings(run) if f.severity is Severity.ERROR and not f.waived_by]


def test_a_failure_outranks_pending_reviews(root: Path) -> None:
    add_model(
        root,
        CI,
        "eqnull",
        "SELECT customer_id\nFROM source.core.customers\nWHERE closed_at = NULL\n",
    )
    assert run_pipeline(load(root), profile="full", use_cache=False).exit_code == 1


def test_blocked_without_a_cause_is_still_not_success(root: Path) -> None:
    from dpf.findings import GateKind, GateResult
    from dpf.pipeline import PipelineRun

    blocked = GateResult(
        gate_id="g", uses="g", kind=GateKind.DETERMINISTIC, product="p", status=Status.BLOCKED
    )
    assert PipelineRun(results=[blocked]).exit_code == 1
    assert (
        PipelineRun(
            load_findings=[Finding(rule="LOAD001", severity=Severity.ERROR, message="x")]
        ).exit_code
        == 1
    )
    assert PipelineRun().exit_code == 0


def test_finding_identity_ignores_line_numbers_but_not_content() -> None:
    a = Finding(rule="R", severity=Severity.ERROR, message="m", file="f", line=1)
    b = a.model_copy(update={"line": 99})
    c = a.model_copy(update={"message": "other"})
    assert a.identity == b.identity
    assert a.identity != c.identity
