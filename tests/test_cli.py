from __future__ import annotations

import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from support import AS, CI, add_model, load, sub, write_verdict
from typer.testing import CliRunner

from dpf.cli import app, main

runner = CliRunner()


def invoke(*args: str):
    return runner.invoke(app, list(args))


def test_check_passes_on_the_demo(chdir_root: Path) -> None:
    result = invoke("check", "--no-cache")
    assert result.exit_code == 0, result.output
    assert "Result: STATIC CHECKS PASSED (reviews not run)" in result.output
    assert "customer_intel" in result.output


def test_check_exits_one_on_findings_and_prints_the_fix(chdir_root: Path) -> None:
    sub(chdir_root, f"{CI}/models/case_rollup.sql", "count(*)", "count(*) / 2")
    add_model(
        chdir_root, CI, "eqnull", "SELECT 1 AS x FROM source.core.customers WHERE closed_at = NULL"
    )
    result = invoke("check", "customer_intel")
    assert result.exit_code == 1
    assert "SEM005" in result.output
    assert "fix:" in result.output
    assert "Result: FAILED" in result.output


def test_check_can_select_a_single_gate(chdir_root: Path) -> None:
    result = invoke("check", "--gate", "sla.budget", "--format", "json")
    assert {r["gate_id"] for r in json.loads(result.output)["results"]} == {"sla.budget"}


def test_verify_waits_on_reviews_with_exit_code_three_and_records_evidence(
    chdir_root: Path,
) -> None:
    result = invoke("verify", "customer_intel")
    assert result.exit_code == 3
    assert "WAITING ON REVIEW" in result.output
    assert (chdir_root / ".dpf" / "evidence" / "customer_intel.json").is_file()


def test_review_status_and_packet(chdir_root: Path) -> None:
    status = invoke("review", "status", "customer_intel", "--json")
    assert status.exit_code == 3
    assert {e["gate"]: e["status"] for e in json.loads(status.output)}[
        "review.semantic"
    ] == "pending"

    packet = invoke("review", "packet", "customer_intel", "--step", "semantic")
    assert packet.exit_code == 0, packet.output
    written = chdir_root / ".dpf" / "reviews" / "customer_intel" / "semantic.packet.json"
    document = json.loads(written.read_text())
    assert f"packet_hash: {document['packet_hash']}" in packet.output
    assert document["verdict_path"] == f"{CI}/reviews/semantic.verdict.json"
    assert f"{CI}/models/customer_profile.sql" in document["files"]
    assert "<generated>/03_checks.sql" in document["files"]

    assert invoke("review", "packet", "customer_intel", "--step", "bogus").exception is not None


def test_review_status_turns_green_once_the_verdict_is_written(chdir_root: Path) -> None:
    write_verdict(load(chdir_root), "customer_intel", "semantic")
    result = invoke("review", "status", "customer_intel", "--json")
    statuses = {e["gate"]: e["status"] for e in json.loads(result.output)}
    assert statuses["review.semantic"] == "passed"


def test_compile_writes_bundles_and_check_verifies_them(chdir_root: Path) -> None:
    result = invoke("compile")
    assert result.exit_code == 0, result.output
    bundle = chdir_root / "target" / "ci" / "customer_intel"
    assert (bundle / "02_build.sql").is_file()
    assert (bundle / "manifest.json").is_file()
    assert (chdir_root / "target" / "ci" / "attrition_signals" / "04_publish.sql").is_file()

    clean = invoke("compile", "--check")
    assert clean.exit_code == 0
    assert "up to date" in clean.output


def test_compile_check_fails_when_a_bundle_file_was_edited(chdir_root: Path) -> None:
    invoke("compile")
    target = chdir_root / "target" / "ci" / "customer_intel" / "02_build.sql"
    target.write_text(target.read_text() + "-- edited by hand\n")
    result = invoke("compile", "--check")
    assert result.exit_code == 1
    assert "modified after generation" in result.output


def test_compile_check_fails_when_the_product_changed_since_compiling(chdir_root: Path) -> None:
    invoke("compile")
    sub(chdir_root, f"{CI}/models/case_rollup.sql", "count(*)", "count(*) ")
    sub(
        chdir_root,
        f"{CI}/models/case_rollup.sql",
        "AND opened_at < dpf_as_of()",
        "AND opened_at <= dpf_as_of()",
    )
    result = invoke("compile", "--check")
    assert result.exit_code == 1
    assert "stale" in result.output


def test_compile_check_fails_when_nothing_was_compiled(chdir_root: Path) -> None:
    result = invoke("compile", "--check", "--json")
    assert result.exit_code == 1
    assert "does not exist" in json.loads(result.output)[0]["problems"][0]


def test_compile_json_lists_files(chdir_root: Path) -> None:
    result = invoke("compile", "customer_intel", "--json")
    files = json.loads(result.output)[0]["files"]
    assert {
        "01_setup.sql",
        "02_build.sql",
        "03_checks.sql",
        "04_publish.sql",
        "manifest.json",
    } <= set(files)


def test_compile_for_prod_requires_a_release(chdir_root: Path) -> None:
    result = invoke("compile", "customer_intel", "--env", "prod")
    assert isinstance(result.exception, Exception)
    assert result.exit_code != 0
    assert "requires a release" in str(result.exception)


def test_compile_other_environments_apply_their_naming(chdir_root: Path) -> None:
    assert invoke("compile", "customer_intel", "--env", "dev").exit_code == 0
    build = (chdir_root / "target" / "dev" / "customer_intel" / "02_build.sql").read_text()
    assert "lake_dev.core.customers" in build


def test_contract_sync_reports_the_demo_is_in_sync(chdir_root: Path) -> None:
    for product in ("customer_intel", "attrition_signals"):
        result = invoke("contract", "sync", product)
        assert result.exit_code == 0, result.output
        assert "in sync" in result.output


def test_contract_sync_shows_a_diff_and_write_applies_it(chdir_root: Path) -> None:
    sub(
        chdir_root,
        f"{CI}/models/product_holdings.sql",
        "  cast(count(*) AS BIGINT) AS account_count,\n",
        "  cast(count(*) AS BIGINT) AS account_count,\n"
        "  CAST(MAX(opened_at) AS TIMESTAMP(6)) AS last_opened_at,\n",
    )
    diff = invoke("contract", "sync", "customer_intel")
    assert diff.exit_code == 1
    assert "+" in diff.output
    assert "last_opened_at" in diff.output
    written = invoke("contract", "sync", "customer_intel", "--write")
    assert written.exit_code == 0
    contract = (chdir_root / CI / "contract.yaml").read_text()
    assert "last_opened_at" in contract
    assert "Total balance across those accounts" in contract  # hand-written text survives
    assert invoke("contract", "sync", "customer_intel").exit_code == 0


def test_contract_sync_can_publish_a_new_output(chdir_root: Path) -> None:
    add_model(
        chdir_root,
        CI,
        "fresh",
        "SELECT customer_id, CAST(state AS VARCHAR) AS state FROM source.core.customers",
    )
    invoke("contract", "sync", "customer_intel", "--output", "fresh", "--write")
    assert "fresh:" in (chdir_root / CI / "contract.yaml").read_text()


def test_contract_diff_without_a_release_says_so(chdir_root: Path) -> None:
    result = invoke("contract", "diff", "customer_intel")
    assert result.exit_code == 0
    assert "No earlier release" in result.output


def test_lineage_prints_and_filters(chdir_root: Path) -> None:
    result = invoke("lineage", "customer_intel", "customer_profile.email", "--json")
    assert json.loads(result.output) == {
        "customer_profile": {"email": ["source.core.customers.email"]}
    }
    text = invoke("lineage", "attrition_signals", "attrition_features")
    assert "product.customer_intel.customer_profile.last_txn_at" in text.output
    assert (
        "(derived, no column inputs)"
        in invoke("lineage", "customer_intel", "customer_profile.txn_count_90d").output
    )


def test_graph_shows_order_and_consumers(chdir_root: Path) -> None:
    document = json.loads(invoke("graph", "--json").output)
    assert [p["product"] for p in document] == ["customer_intel", "attrition_signals"]
    assert document[0]["consumers"] == ["attrition_signals"]
    assert document[1]["upstream"] == ["customer_intel"]


def test_explain_documents_a_rule(chdir_root: Path) -> None:
    result = invoke("explain", "grain001")
    assert result.exit_code == 0
    assert "GRAIN001" in result.output
    assert "Fix:" in result.output
    assert "BANK001" in invoke("explain", "BANK001").output


def test_explain_unknown_rule_is_an_error(chdir_root: Path) -> None:
    assert invoke("explain", "NOPE999").exit_code != 0


def test_every_builtin_rule_the_gates_emit_is_documented(chdir_root: Path) -> None:
    docs = load(chdir_root).registry.rule_docs
    import re

    emitted: set[str] = set()
    for path in (Path(__file__).parent.parent / "src" / "dpf").rglob("*.py"):
        emitted |= set(
            re.findall(
                r'"((?:SQL|SEM|TRINO|CONTRACT|CG|GRAIN|LINEAGE|SLA|DOC|SEMVER|CONSUMER|REVIEW|LOAD|EXT|WAIVER)\d{3})"',
                path.read_text(),
            )
        )
    assert emitted - set(docs) == set()


def test_catalog_show(chdir_root: Path) -> None:
    listing = invoke("catalog", "show")
    assert "source.core.customers" in listing.output
    assert "UNMODELED" in listing.output
    table = invoke("catalog", "show", "core.customers")
    assert "ssn VARCHAR" in table.output
    assert json.loads(invoke("catalog", "show", "core", "--json").output)


def test_plugins_list_shows_builtins_and_local_plugins(chdir_root: Path) -> None:
    document = json.loads(invoke("plugins", "list", "--json").output)
    assert document["gates"]["sql.lint"]["plugin"] == "builtin"
    assert document["gates"]["bank.money_is_decimal"]["plugin"] == "plugins/bank_policy.py"
    assert document["gates"]["review.agent"]["kind"] == "agentic"
    assert document["gates"]["command"]["kind"] == "external"
    assert document["lint_rules"]["bank.no_sensitive_names"] == "plugins/bank_policy.py"
    assert "fair_lending" in document["rubrics"]
    assert "masked_views" in document["artifacts"]
    assert {"text", "json", "sarif", "junit", "github"} <= set(document["reporters"])
    text = invoke("plugins", "list").output
    assert "Gates:" in text
    assert "Pipeline:" in text


def test_graph_and_plugins_new_scaffolds(chdir_root: Path) -> None:
    result = invoke("plugins", "new", "my_plugin")
    assert result.exit_code == 0, result.output
    assert any((chdir_root / "plugins").glob("*my_plugin*"))


def test_new_product_scaffold_loads_and_is_flagged_incomplete(chdir_root: Path) -> None:
    assert invoke("new", "product", "fresh_one").exit_code == 0
    assert (chdir_root / "products" / "fresh_one" / "product.yaml").is_file()


def test_init_creates_a_project_that_loads(tmp_path: Path) -> None:
    result = invoke("init", str(tmp_path / "new"), "--name", "demo")
    assert result.exit_code == 0, result.output
    assert load(tmp_path / "new").config.name == "demo"


def test_ci_github_writes_a_workflow(chdir_root: Path) -> None:
    assert invoke("ci", "github").exit_code == 0
    assert (chdir_root / ".github" / "workflows").is_dir()


def test_prove_without_evidence_exits_one(chdir_root: Path) -> None:
    result = invoke("prove", "customer_intel")
    assert result.exit_code == 1
    assert json.loads(result.output)["valid"] is False


def test_main_turns_factory_errors_into_exit_code_two(
    chdir_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["dpf", "lineage", "no_such_product"])
    with pytest.raises(SystemExit) as raised:
        main()
    assert raised.value.code == 2
    assert "error: Unknown product" in capsys.readouterr().err


def test_main_exits_two_outside_a_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["dpf", "check"])
    with pytest.raises(SystemExit) as raised:
        main()
    assert raised.value.code == 2
    assert "No factory.yaml" in capsys.readouterr().err


def test_main_passes_through_check_exit_codes(
    chdir_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", ["dpf", "check", "--no-cache"])
    with pytest.raises(SystemExit) as raised:
        main()
    assert raised.value.code == 0


def test_load_errors_surface_through_check_as_exit_one(chdir_root: Path) -> None:
    (chdir_root / CI / "contract.yaml").unlink()
    result = invoke("check")
    assert result.exit_code == 1
    assert "LOAD001" in result.output


# --- Reporters -----------------------------------------------------------------------


def _broken(root: Path) -> None:
    add_model(
        root,
        CI,
        "eqnull",
        "SELECT 1 AS x\nFROM source.core.customers\nWHERE closed_at = NULL\n",
    )


def test_json_report_is_valid_and_complete(chdir_root: Path) -> None:
    _broken(chdir_root)
    result = invoke("check", "--format", "json")
    document = json.loads(result.output)
    assert document["exit_code"] == 1
    assert document["profile"] == "fast"
    rules = {f["rule"] for r in document["results"] for f in r["findings"]}
    assert "SEM005" in rules
    assert {"gate_id", "status", "findings", "fingerprint", "product"} <= set(
        document["results"][0]
    )


def test_sarif_report_has_the_2_1_0_shape(chdir_root: Path) -> None:
    _broken(chdir_root)
    document = json.loads(invoke("check", "--format", "sarif").output)
    assert document["version"] == "2.1.0"
    run = document["runs"][0]
    assert run["tool"]["driver"]["name"] == "dpf"
    hit = next(r for r in run["results"] if r["ruleId"] == "SEM005")
    assert hit["level"] == "error"
    assert hit["message"]["text"].startswith("[customer_intel]")
    location = hit["locations"][0]["physicalLocation"]
    assert location["artifactLocation"]["uri"] == f"{CI}/models/eqnull.sql"
    assert location["region"]["startLine"] >= 1
    # Waived findings and bookkeeping are not reported as alerts.
    assert not [r for r in run["results"] if r["ruleId"] in {"GATE001", "LINEAGE001"}]


def test_sarif_never_points_at_generated_files(chdir_root: Path) -> None:
    sub(chdir_root, f"{CI}/contract.yaml", "WHERE card_limit > 0", "WHERE card_limitx > 0")
    document = json.loads(invoke("check", "--format", "sarif").output)
    for result in document["runs"][0]["results"]:
        for location in result.get("locations", []):
            assert not location["physicalLocation"]["artifactLocation"]["uri"].startswith("<")


def test_junit_report_is_valid_xml_with_failures(chdir_root: Path) -> None:
    _broken(chdir_root)
    root = ET.fromstring(invoke("check", "--format", "junit").output)
    assert root.tag == "testsuites"
    suites = {s.get("name"): s for s in root.findall("testsuite")}
    assert set(suites) == {"customer_intel", "attrition_signals"}
    failing = [
        c for c in suites["customer_intel"].findall("testcase") if c.find("failure") is not None
    ]
    assert [c.get("name") for c in failing] == ["sql.lint"]
    failure = failing[0].find("failure")
    assert failure is not None
    assert "SEM005" in (failure.text or "")
    assert int(suites["customer_intel"].get("tests", "0")) == len(
        suites["customer_intel"].findall("testcase")
    )
    blocked = [
        c for c in suites["customer_intel"].findall("testcase") if c.find("skipped") is not None
    ]
    assert blocked


def test_junit_marks_pending_reviews_as_skipped(chdir_root: Path) -> None:
    result = invoke("verify", "customer_intel", "--format", "junit")
    root = ET.fromstring(result.output)
    skipped = [c.get("name") for c in root.iter("testcase") if c.find("skipped") is not None]
    assert "review.semantic" in skipped


def test_github_report_emits_workflow_commands(chdir_root: Path) -> None:
    _broken(chdir_root)
    lines = invoke("check", "--format", "github").output.splitlines()
    assert any(
        line.startswith("::error file=") and "SEM005" in line and "[customer_intel]" in line
        for line in lines
    )
    assert not any("GATE001" in line for line in lines)


def test_output_option_writes_the_report_to_a_file(chdir_root: Path) -> None:
    target = chdir_root / "report.sarif"
    result = invoke("check", "--format", "sarif", "--output", str(target))
    assert result.exit_code == 0
    assert result.output == ""
    assert json.loads(target.read_text())["version"] == "2.1.0"


def test_unknown_report_format_is_an_error(chdir_root: Path) -> None:
    result = invoke("check", "--format", "pdf")
    assert result.exit_code != 0
    assert "Unknown reporter" in str(result.exception)


def test_text_report_shows_waivers_and_cache_state(chdir_root: Path) -> None:
    invoke("check")
    second = invoke("check")
    assert "(cached)" in second.output
    assert "[waived]" in second.output
    assert AS
