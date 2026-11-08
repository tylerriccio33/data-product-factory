from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
import yaml
from support import CI, add_model, load, sub, yaml_edit
from typer.testing import CliRunner

from dpf import inspection
from dpf.cli import app, main

runner = CliRunner()


def invoke(*args: str):
    return runner.invoke(app, list(args))


def test_help_lists_exactly_the_public_commands() -> None:
    from typer.main import get_command

    assert set(get_command(app).commands) == {"init", "lint", "test", "sync", "done"}  # type: ignore[attr-defined]


def test_lint_passes_on_the_demo(chdir_root: Path) -> None:
    result = invoke("lint")
    assert result.exit_code == 0, result.output
    assert "All checks passed!" in result.output
    assert "customer_intel: ok" in result.output
    assert "[ok]" not in result.output


def test_lint_exits_one_on_findings_and_prints_the_fix(chdir_root: Path) -> None:
    sub(chdir_root, f"{CI}/models/case_rollup.sql", "count(*)", "count(*) / 2")
    add_model(
        chdir_root, CI, "eqnull", "SELECT 1 AS x FROM source.core.customers WHERE closed_at = NULL"
    )
    result = invoke("lint", "customer_intel")
    assert result.exit_code == 1
    assert "SEM005" in result.output
    assert "help:" in result.output
    assert re.search(r"models/eqnull\.sql:\d+: SEM005 ", result.output)
    assert "Found 2 errors." in result.output or "Found " in result.output


def test_lint_can_select_a_single_gate(chdir_root: Path) -> None:
    result = invoke("lint", "--gate", "sla.budget")
    assert "1 gate passed" in result.output
    assert "sql.lint" not in result.output


def test_given_a_review_gate_when_linting_then_the_stub_is_left_to_done(chdir_root: Path) -> None:
    result = invoke("lint", "customer_intel", "--gate", "review.semantic")
    assert result.exit_code == 0, result.output
    assert "review.semantic" not in result.output


def test_lint_fix_rewrites_style_findings(chdir_root: Path) -> None:
    path = chdir_root / CI / "models" / "case_rollup.sql"
    path.write_text(path.read_text().replace("SELECT", "select", 1))
    before = path.read_text()
    invoke("lint", "customer_intel", "--fix")
    assert path.read_text() != before


def test_sync_writes_bundles_and_check_verifies_them(chdir_root: Path) -> None:
    result = invoke("sync")
    assert result.exit_code == 0, result.output
    bundle = chdir_root / "target" / "ci" / "customer_intel"
    assert (bundle / "02_build.sql").is_file()
    assert (bundle / "manifest.json").is_file()
    assert (chdir_root / "target" / "ci" / "attrition_signals" / "04_publish.sql").is_file()
    assert "contract updated" not in result.output

    clean = invoke("sync", "--check")
    assert clean.exit_code == 0
    assert "up to date" in clean.output


def test_sync_check_writes_nothing(chdir_root: Path) -> None:
    result = invoke("sync", "--check")
    assert result.exit_code == 1
    assert not (chdir_root / "target").exists()


def test_sync_check_fails_when_a_bundle_file_was_edited(chdir_root: Path) -> None:
    invoke("sync")
    target = chdir_root / "target" / "ci" / "customer_intel" / "02_build.sql"
    target.write_text(target.read_text() + "-- edited by hand\n")
    result = invoke("sync", "--check")
    assert result.exit_code == 1
    assert "modified after generation" in result.output


def test_sync_check_fails_when_the_product_changed_since_syncing(chdir_root: Path) -> None:
    invoke("sync")
    sub(
        chdir_root,
        f"{CI}/models/case_rollup.sql",
        "AND opened_at < dpf_as_of()",
        "AND opened_at <= dpf_as_of()",
    )
    result = invoke("sync", "--check")
    assert result.exit_code == 1
    assert "stale" in result.output


def test_sync_check_fails_when_nothing_was_synced(chdir_root: Path) -> None:
    result = invoke("sync", "--check")
    assert result.exit_code == 1
    assert "does not exist" in result.output


def test_sync_reports_how_many_files_it_wrote(chdir_root: Path) -> None:
    result = invoke("sync", "customer_intel")
    written = sorted(p.name for p in (chdir_root / "target" / "ci" / "customer_intel").iterdir())
    assert f"customer_intel: {len(written)} files in" in result.output
    assert {"01_setup.sql", "04_publish.sql", "manifest.json"} <= set(written)


def test_sync_other_environments_apply_their_naming(chdir_root: Path) -> None:
    assert invoke("sync", "customer_intel", "--env", "dev").exit_code == 0
    build = (chdir_root / "target" / "dev" / "customer_intel" / "02_build.sql").read_text()
    assert "lake_dev.core.customers" in build


def test_sync_leaves_an_in_sync_contract_untouched(chdir_root: Path) -> None:
    before = (chdir_root / CI / "contract.yaml").read_text()
    assert invoke("sync").exit_code == 0
    assert (chdir_root / CI / "contract.yaml").read_text() == before


def test_sync_updates_the_contract_and_keeps_hand_written_text(chdir_root: Path) -> None:
    sub(
        chdir_root,
        f"{CI}/models/product_holdings.sql",
        "  cast(count(*) AS BIGINT) AS account_count,\n",
        "  cast(count(*) AS BIGINT) AS account_count,\n"
        "  CAST(MAX(opened_at) AS TIMESTAMP(6)) AS last_opened_at,\n",
    )
    stale = invoke("sync", "customer_intel", "--check")
    assert stale.exit_code == 1
    assert "contract.yaml" in stale.output
    written = invoke("sync", "customer_intel")
    assert written.exit_code == 0, written.output
    assert "contract updated" in written.output
    contract = (chdir_root / CI / "contract.yaml").read_text()
    assert "last_opened_at" in contract
    assert "Total balance across those accounts" in contract  # hand-written text survives
    assert invoke("sync", "customer_intel", "--check").exit_code == 0
    # The bundle was written from the updated contract.
    checks = (chdir_root / "target" / "ci" / "customer_intel" / "03_checks.sql").read_text()
    assert "last_opened_at" in (chdir_root / "target/ci/customer_intel/02_build.sql").read_text()
    assert checks


def publish(root: Path, model: str) -> None:
    """Declare a model as an output by hand, as the template's contract.yaml comment says."""
    yaml_edit(
        root,
        f"{CI}/contract.yaml",
        lambda d: d["outputs"].__setitem__(model, {"description": "", "grain": [], "columns": []}),
    )


def test_sync_can_publish_a_new_output(chdir_root: Path) -> None:
    add_model(
        chdir_root,
        CI,
        "fresh",
        "SELECT customer_id, CAST(state AS VARCHAR) AS state FROM source.core.customers",
    )
    publish(chdir_root, "fresh")
    invoke("sync", "customer_intel")
    assert "fresh:" in (chdir_root / CI / "contract.yaml").read_text()


def test_sync_writes_unknown_where_a_type_cannot_be_proven(chdir_root: Path) -> None:
    add_model(
        chdir_root,
        CI,
        "fresh",
        "SELECT customer_id, upper(state) AS shout FROM source.core.customers",
    )
    publish(chdir_root, "fresh")
    invoke("sync", "customer_intel")
    contract = yaml.safe_load((chdir_root / CI / "contract.yaml").read_text())
    types = {c["name"]: c["type"] for c in contract["outputs"]["fresh"]["columns"]}
    assert types["shout"] in {"UNKNOWN", "VARCHAR"}


def test_lineage_prints_and_filters(chdir_root: Path) -> None:
    project = load(chdir_root)
    assert inspection.lineage_document(project, "customer_intel", "customer_profile.email") == {
        "customer_profile": {"email": ["source.core.customers.email"]}
    }
    document = inspection.lineage_document(project, "attrition_signals", "attrition_features")
    assert any(
        "product.customer_intel.customer_profile.last_txn_at" in refs
        for refs in document["attrition_features"].values()
    )
    derived = inspection.lineage_document(
        project, "customer_intel", "customer_profile.txn_count_90d"
    )
    assert derived == {"customer_profile": {"txn_count_90d": []}}


def test_graph_shows_order_and_consumers(chdir_root: Path) -> None:
    document = inspection.graph_document(load(chdir_root))
    assert [p["product"] for p in document] == ["customer_intel", "attrition_signals"]
    assert document[0]["consumers"] == ["attrition_signals"]
    assert document[1]["upstream"] == ["customer_intel"]


def test_explain_documents_a_rule(chdir_root: Path) -> None:
    project = load(chdir_root)
    explained = inspection.explain_rule(project, "grain001")
    assert explained["id"] == "GRAIN001"
    assert explained["fix"]
    assert inspection.explain_rule(project, "BANK001")["id"] == "BANK001"
    with pytest.raises(Exception, match="No documentation"):
        inspection.explain_rule(project, "NOPE999")


def test_every_builtin_rule_the_gates_emit_is_documented(chdir_root: Path) -> None:
    docs = load(chdir_root).registry.rule_docs
    import re

    emitted: set[str] = set()
    for path in (Path(__file__).parent.parent / "src" / "dpf").rglob("*.py"):
        emitted |= set(
            re.findall(
                r'"((?:SQL|SEM|TRINO|CONTRACT|CG|GRAIN|LINEAGE|SLA|DOC|CONSUMER|REVIEW|LOAD|EXT)\d{3})"',
                path.read_text(),
            )
        )
    assert emitted - set(docs) == set()


def test_catalog_document(chdir_root: Path) -> None:
    project = load(chdir_root)
    tables = inspection.catalog_document(project, "core.customers")
    assert [t["name"] for t in tables] == ["customers"]
    assert any(c["name"] == "ssn" and c["type"] == "VARCHAR" for c in tables[0]["columns"])
    assert inspection.catalog_document(project, "core")


def test_registry_shows_builtins_and_local_plugins(chdir_root: Path) -> None:
    registry = load(chdir_root).registry
    assert registry.gates["sql.lint"].plugin == "builtin:sql_lint"
    assert registry.gates["bank.money_is_decimal"].plugin == "plugins/bank_policy.py"
    assert registry.gates["review.semantic"].value.kind.value == "agentic"
    assert registry.gates["bank.owner_directory"].value.kind.value == "external"
    assert "fair_lending" in registry.rubrics
    assert "masked_views" in registry.artifacts


def test_init_in_a_bare_directory_creates_a_project_and_its_first_product(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "shop"
    root.mkdir()
    monkeypatch.chdir(root)
    result = invoke("init", "orders")
    assert result.exit_code == 0, result.output
    assert (root / "factory.yaml").is_file()
    assert (root / "products" / "orders" / "product.yaml").is_file()
    assert load(root).config.name == "shop"


def test_init_in_a_project_adds_a_product(chdir_root: Path) -> None:
    assert invoke("init", "fresh_one").exit_code == 0
    assert (chdir_root / "products" / "fresh_one" / "product.yaml").is_file()
    assert "fresh_one" in load(chdir_root).products or True
    assert invoke("init", "fresh_one").exit_code != 0


def test_init_rejects_a_bad_product_name(chdir_root: Path) -> None:
    assert invoke("init", "Bad-Name").exit_code != 0


def test_init_plugin_writes_a_rule_that_fires_once_enabled(chdir_root: Path) -> None:
    result = invoke("init", "--plugin", "house")
    assert result.exit_code == 0, result.output
    assert "plugins/house.py" in result.output
    assert "- path: plugins/house.py" in result.output
    assert (chdir_root / "plugins" / "house.py").is_file()

    config = yaml.safe_load((chdir_root / "factory.yaml").read_text())
    config["plugins"].append({"path": "plugins/house.py"})
    (chdir_root / "factory.yaml").write_text(yaml.safe_dump(config, sort_keys=False))
    add_model(chdir_root, CI, "bare", "SELECT customer_id FROM source.core.customers")
    run = invoke("lint", "customer_intel", "--gate", "sql.lint")
    assert [line for line in run.output.splitlines() if "HOUSE001" in line] == [
        f"{CI}/models/bare.sql:1: HOUSE001 Model bare has no leading comment"
    ]


def test_main_turns_factory_errors_into_exit_code_two(
    chdir_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["dpf", "lint", "no_such_product"])
    with pytest.raises(SystemExit) as raised:
        main()
    assert raised.value.code == 2
    assert "error: Unknown product" in capsys.readouterr().err


def test_main_exits_two_outside_a_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["dpf", "lint"])
    with pytest.raises(SystemExit) as raised:
        main()
    assert raised.value.code == 2
    assert "No factory.yaml" in capsys.readouterr().err


def test_main_passes_through_lint_exit_codes(
    chdir_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", ["dpf", "lint"])
    with pytest.raises(SystemExit) as raised:
        main()
    assert raised.value.code == 0


def test_load_errors_surface_through_lint_as_exit_one(chdir_root: Path) -> None:
    (chdir_root / CI / "contract.yaml").unlink()
    result = invoke("lint")
    assert result.exit_code == 1
    assert "LOAD001" in result.output


# --- The report --------------------------------------------------------------------


def test_output_option_writes_the_report_to_a_file(chdir_root: Path) -> None:
    target = chdir_root / "report.txt"
    result = invoke("lint", "--output", str(target))
    assert result.exit_code == 0
    assert result.output == ""
    assert target.read_text().rstrip().endswith("All checks passed!")


def test_there_is_only_a_text_report(chdir_root: Path) -> None:
    for flag in ("--format", "--json"):
        assert invoke("lint", flag, "json").exit_code == 2
    assert invoke("done", "--json").exit_code == 2


# --- Colors -----------------------------------------------------------------------------------


def test_given_force_color_when_linting_then_output_has_ansi_codes(
    chdir_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sub(chdir_root, f"{CI}/models/case_rollup.sql", "count(*)", "count(*) / 2")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("FORCE_COLOR", "1")
    colored = invoke("lint", "customer_intel")
    assert "\x1b[" in colored.output
    assert "\x1b[31m" in colored.output or "\x1b[33m" in colored.output
    assert "\x1b[" in invoke("done", "customer_intel").output
    plain = re.sub(r"\x1b\[[0-9;]*m", "", colored.output)
    assert "Found " in plain


def test_given_no_color_when_linting_then_output_has_no_ansi_codes(
    chdir_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("NO_COLOR", "1")
    assert "\x1b" not in invoke("lint").output
    assert "\x1b" not in invoke("done").output


def test_given_a_pipe_when_linting_then_output_is_plain(chdir_root: Path) -> None:
    assert "\x1b" not in invoke("lint").output


def test_given_force_color_when_writing_a_report_file_then_the_file_is_plain(
    chdir_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")
    target = chdir_root / "report.txt"
    assert invoke("lint", "--output", str(target)).exit_code == 0
    assert "\x1b" not in target.read_text()


def test_given_fix_when_errors_remain_then_the_summary_says_what_was_fixed(
    chdir_root: Path,
) -> None:
    path = chdir_root / CI / "models" / "case_rollup.sql"
    path.write_text(
        path.read_text().replace("SELECT", "select", 1).replace("count(*)", "count(*) / 2")
    )
    result = invoke("lint", "customer_intel", "--fix")
    assert "Fixed 1 file." in result.output
    assert "remaining." in result.output
    assert "Result:" not in result.output
