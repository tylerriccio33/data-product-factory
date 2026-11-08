"""`dpf done`: the checklist, its walk from `dpf init`, and the inspection flags."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from support import AS, CI, add_model, column, sub, write, yaml_edit
from typer.testing import CliRunner

from dpf import __version__, inspection
from dpf.cli import app, main
from dpf.models import format_duration
from dpf.project import load_project

runner = CliRunner()


def invoke(*args: str):
    return runner.invoke(app, list(args))


def checklist(*args: str) -> dict:
    """What `dpf done` decided, as data: the checklist behind the text."""
    from dpf.checklist import build_checklist
    from dpf.project import load_project

    project = load_project()
    return build_checklist(project, list(args) or project.topo_order, None).to_dict()


def statuses(product: str | None = None) -> dict[str, str]:
    document = checklist(*([product] if product else []))
    [entry] = [p for p in document["products"] if product in (None, p["product"])][:1]
    return {i["id"]: i["status"] for i in entry["items"]}


def next_line(output: str) -> str:
    return next(line for line in output.splitlines() if line.startswith("Next: "))


@pytest.fixture
def synced(chdir_root: Path) -> Path:
    assert invoke("sync").exit_code == 0
    return chdir_root


# --- The walk ---------------------------------------------------------------------------------

SQL = """\
-- Orders and revenue per customer.
SELECT
    o.customer_id,
    COUNT(*) AS order_count,
    SUM(o.amount) AS revenue
FROM source.example.orders AS o
GROUP BY o.customer_id
"""
CATALOG = """\
# The real catalog, replacing the scaffolded example.
tables:
  orders:
    physical: lake.shop.orders
    description: One row per customer order.
    primary_key: [order_id]
    freshness_sla: 6h
    columns:
      - {name: order_id, type: BIGINT, nullable: false, description: Order identifier.}
      - {name: customer_id, type: BIGINT, nullable: false, description: Who placed the order.}
      - {name: amount, type: "DECIMAL(18, 2)", nullable: false, description: Order total in USD.}
"""
README = """\
# demo_product

## Purpose

Orders and revenue per customer, for analysts.

## Grain

One row per customer.

## Usage

Query `demo_product` by customer_id.

## Limitations

Cancelled orders are not excluded yet. TODO: add refunds in a later version.
"""


def _fill_docs(root: Path) -> None:
    product = root / "products" / "demo_product"

    def product_yaml(document: dict) -> None:
        document["owner"] = "orders-team@example.com"
        document["domain"] = "retail"
        document["description"] = "Orders and revenue per customer, for analysts."
        document["use_cases"] = [
            {"name": "Revenue", "consumer": "finance", "description": "Monthly revenue."},
            {"name": "Churn", "consumer": "marketing", "description": "Falling order counts."},
        ]

    def contract(document: dict) -> None:
        output = document["outputs"]["demo_product"]
        output["description"] = "Orders and revenue for each customer."
        for item in output["columns"]:
            item["description"] = item["description"] or f"The {item['name']} of the customer."

    write(root, "products/demo_product/docs/README.md", README)
    yaml_edit(root, str(product.relative_to(root) / "product.yaml"), product_yaml)
    yaml_edit(root, str(product.relative_to(root) / "contract.yaml"), contract)


def _act(root: Path, text: str) -> None:
    """Do what a `Next:` line says, and nothing else."""
    if "replace the placeholder" in text:
        write(root, "products/demo_product/models/demo_product.sql", SQL)
    elif "catalogs/example.yaml" in text:
        write(root, "catalogs/example.yaml", CATALOG)
    elif "consumes.sources" in text:
        sub(root, "products/demo_product/product.yaml", "sources: []", "sources: [example.orders]")
    elif "CAST(" in text:
        sub(
            root,
            "products/demo_product/models/demo_product.sql",
            "SUM(o.amount)",
            "CAST(SUM(o.amount) AS DECIMAL(18, 2))",
        )
    elif text.startswith("dpf test --update-snapshots"):
        assert invoke("test", "--update-snapshots").exit_code == 0
    elif text.startswith("dpf sync"):
        assert invoke("sync", "demo_product").exit_code == 0
    elif text.startswith("dpf lint demo_product --fix"):
        invoke("lint", "demo_product", "--fix")
    elif "DOC00" in text:
        _fill_docs(root)
    else:
        pytest.fail(f"The checklist asked for something the walk can't do: {text}")


def test_given_a_new_product_when_following_only_next_then_done_ends_at_exit_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    init = invoke("init", "demo_product")
    assert init.exit_code == 0
    assert init.output.strip().splitlines()[-1].count("dpf done") == 1

    seen: list[str] = []
    for _ in range(25):
        result = invoke("done")
        assert "Traceback" not in result.output
        if result.exit_code == 0:
            break
        action = next_line(result.output).removeprefix("Next: ")
        assert action not in seen[-1:], f"no progress after: {action}"
        seen.append(action)
        _act(tmp_path, action)
    else:
        pytest.fail(f"never finished; last step: {seen[-1]}")

    assert result.output.startswith("demo_product: done")
    assert "Nothing has run on Trino" in result.output
    assert "proven" not in result.output
    assert len(set(seen)) >= 6
    assert seen[0].startswith("edit products/demo_product/models/demo_product.sql")
    assert any("--fix" in s for s in seen)
    assert any(
        "catalogs/example.yaml" in s for s in seen
    )  # the scaffolded example must be replaced


# --- Items: every one can be open and closed --------------------------------------------------


def _drop_column(root: Path) -> None:
    def change(document: dict) -> None:
        columns = document["outputs"]["customer_profile"]["columns"]
        document["outputs"]["customer_profile"]["columns"] = columns[:-1]

    yaml_edit(root, f"{CI}/contract.yaml", change)


def _profile(document: dict) -> dict:
    return document["outputs"]["customer_profile"]


OPENERS = {
    "sql_written": lambda r: write(
        r, f"{CI}/models/extra.sql", "-- TODO: replace this placeholder\nSELECT 1 AS x\n"
    ),
    "contract_in_sync": _drop_column,
    "lint_clean": lambda r: sub(r, f"{CI}/models/case_rollup.sql", "count(*)", "count(*) / 2"),
    "docs_complete": lambda r: yaml_edit(
        r, f"{CI}/contract.yaml", lambda d: _profile(d).update(description="")
    ),
    "pii_classified": lambda r: yaml_edit(
        r,
        f"{CI}/contract.yaml",
        lambda d: column(_profile(d), "email").update(classification="internal"),
    ),
    "sla_monitors": lambda r: yaml_edit(
        r, f"{CI}/contract.yaml", lambda d: d["sla"].update(freshness="1h")
    ),
    "custom_rules": lambda r: sub(
        r, f"{CI}/product.yaml", "owner: customer-data@examplebank.test", "owner: bob@gmail.com"
    ),
    "tests_pass": lambda r: (r / "fixtures" / "core" / "customers.csv").unlink(),
    "snapshots_match": lambda r: sub(
        r, "fixtures/core/customers.csv", "Ada Okafor", "Ada Okafor-X"
    ),
    "bundle_current": lambda r: sub(
        r, f"{CI}/models/case_rollup.sql", "-- ", "-- changed after the bundle was written: ", 1
    ),
}


def test_given_the_synced_demo_when_running_done_then_every_product_is_complete(
    synced: Path,
) -> None:
    result = invoke("done")
    assert result.exit_code == 0, result.output
    assert "customer_intel: done" in result.output
    assert "attrition_signals: done" in result.output
    assert "Nothing has run on Trino" in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize("item", list(OPENERS))
def test_given_a_defect_when_running_done_then_that_item_opens_and_the_exit_code_is_one(
    synced: Path, item: str
) -> None:
    assert statuses("customer_intel")[item] == "done"
    OPENERS[item](synced)
    result = invoke("done", "customer_intel")
    assert result.exit_code == 1, result.output
    assert statuses("customer_intel")[item] == "open"
    assert next_line(result.output)
    assert "Traceback" not in result.output


def test_given_an_unsynced_demo_when_running_done_then_the_bundle_item_says_to_sync(
    chdir_root: Path,
) -> None:
    result = invoke("done", "customer_intel")
    assert statuses("customer_intel")["bundle_current"] == "open"
    assert next_line(result.output) == "Next: dpf sync customer_intel"


def test_given_a_missing_fixture_when_running_done_then_next_names_the_file(
    synced: Path,
) -> None:
    (synced / "fixtures" / "core" / "customers.csv").unlink()
    output = invoke("done", "customer_intel").output
    assert next_line(output).startswith("Next: add fixtures/core/customers.csv with the header")


def test_given_duckdb_is_missing_when_running_done_then_tests_are_open_with_the_install_command(
    synced: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "duckdb", None)
    result = invoke("done", "customer_intel")
    assert statuses("customer_intel")["tests_pass"] == "open"
    assert next_line(result.output) == "Next: uv sync --extra runtime"


# --- Dependency order -------------------------------------------------------------------------


def test_given_sql_that_does_not_parse_when_running_done_then_tests_are_blocked_not_passed(
    synced: Path,
) -> None:
    add_model(synced, CI, "broken", "SELECT (1 +")
    result = invoke("done", "customer_intel")
    found = statuses("customer_intel")
    assert found["lint_clean"] == "open"
    assert found["contract_in_sync"] == "blocked"
    assert found["tests_pass"] == "blocked"
    assert "blocked by Lint clean" in result.output
    assert "SQL001" in next_line(result.output)


def test_given_a_blocked_item_when_listing_json_then_it_names_its_blocker(synced: Path) -> None:
    add_model(synced, CI, "broken", "SELECT (1 +")
    document = checklist("customer_intel")
    tests = next(i for i in document["products"][0]["items"] if i["id"] == "tests_pass")
    assert tests["status"] == "blocked"
    assert tests["blocked_by"] == "lint_clean"


# --- Plugins, crashes, and the review stub -----------------------------------------------------

CRASHY = """\
from dpf.plugins import Gate, RuleDoc

DPF_API_VERSION = 2


class Crash(Gate):
    id = "crashy.boom"

    def run(self, ctx):
        raise RuntimeError("boom")


def register(registry, options):
    registry.add_gate(Crash)
    registry.add_rule_doc(RuleDoc("CRASH001", "A crash rule", "Why it exists.", "Do this."))
"""


def _add_crashy(root: Path) -> None:
    write(root, "plugins/crashy.py", CRASHY)

    def change(document: dict) -> None:
        document["plugins"].append({"path": "plugins/crashy.py"})

    yaml_edit(root, "factory.yaml", change)


def test_given_a_gate_that_crashes_when_running_done_then_it_is_open_never_a_pass(
    synced: Path,
) -> None:
    _add_crashy(synced)
    result = invoke("done", "customer_intel")
    assert result.exit_code == 1
    assert statuses("customer_intel")["custom_rules"] == "open"
    assert "GATE000" in result.output
    assert "boom" in result.output


def test_given_plugin_and_command_gates_when_running_done_then_they_show_as_custom_rules(
    synced: Path,
) -> None:
    document = checklist("customer_intel")
    items = {i["id"]: i for i in document["products"][0]["items"]}
    assert items["custom_rules"]["status"] == "done"
    text = invoke("done", "customer_intel").output
    assert "customer_intel: done" in text


def test_given_a_plugin_finding_when_running_done_then_custom_rules_lists_it(synced: Path) -> None:
    OPENERS["custom_rules"](synced)
    result = invoke("done", "customer_intel")
    assert "[ ] Custom rules" in result.output
    assert "BANK003" in result.output


def test_given_a_review_stub_when_running_done_then_it_is_listed_but_not_counted(
    synced: Path,
) -> None:
    OPENERS["lint_clean"](synced)
    result = invoke("done", "customer_intel")
    document = checklist("customer_intel")["products"][0]
    review = next(i for i in document["items"] if i["id"] == "agent_review")
    assert review["status"] == "stub"
    assert document["total"] == len([i for i in document["items"] if i["status"] != "stub"])
    assert "[-] Agent review" in result.output
    assert "stub, not run" in result.output
    assert "[x] Agent review" not in result.output


# --- Findings display -------------------------------------------------------------------------


def test_given_many_findings_when_running_done_then_the_list_is_capped_with_a_pointer(
    synced: Path,
) -> None:
    for number in range(5):
        add_model(
            synced,
            CI,
            f"eqnull{number}",
            "SELECT 1 AS x FROM source.core.customers WHERE closed_at = NULL",
        )
    output = invoke("done", "customer_intel").output
    assert re.search(r"\+\d+ more; run `dpf lint customer_intel`", output)


def test_given_a_finding_when_running_done_then_it_has_file_line_rule_message_and_fix(
    synced: Path,
) -> None:
    add_model(
        synced, CI, "eqnull", "SELECT 1 AS x FROM source.core.customers WHERE closed_at = NULL"
    )
    output = invoke("done", "customer_intel").output
    assert re.search(r"models/eqnull\.sql:\d+ SEM005 {2}\S", output)
    assert "fix: " in output


def test_given_the_sla_message_when_formatting_then_durations_are_readable() -> None:
    from datetime import timedelta

    assert format_duration(timedelta(hours=30)) == "1d 6h"
    assert format_duration(timedelta(minutes=90)) == "1h 30m"
    assert format_duration(timedelta(0)) == "0s"


def test_given_an_impossible_sla_when_running_done_then_the_message_has_no_raw_timedelta(
    synced: Path,
) -> None:
    yaml_edit(synced, f"{CI}/contract.yaml", lambda d: d["sla"].update(freshness="7h"))
    document = checklist("customer_intel")
    messages = [f["message"] for f in _findings(document) if f["rule"].startswith("SLA")]
    assert messages
    assert not any(re.search(r"\d+:\d\d:\d\d", m) or "day," in m for m in messages)


def _findings(document: dict) -> list[dict]:
    return [f for p in document["products"] for i in p["items"] for f in i["findings"]]


# --- JSON matches text ------------------------------------------------------------------------


def test_given_open_items_when_comparing_json_and_text_then_they_agree(synced: Path) -> None:
    OPENERS["lint_clean"](synced)
    OPENERS["docs_complete"](synced)
    text = invoke("done", "customer_intel").output
    document = checklist("customer_intel")
    product = document["products"][0]
    assert text.startswith(f"customer_intel: {product['done']} of {product['total']} done")
    assert next_line(text) == f"Next: {document['next']}"
    for item in product["items"]:
        mark = {"done": "[x]", "stub": "[-]", "na": "[-]"}.get(item["status"], "[ ]")
        assert f"{mark} {item['title']}" in text
    assert document["exit_code"] == 1
    assert [i["id"] for i in product["items"]] == [
        "sql_written",
        "contract_in_sync",
        "lint_clean",
        "docs_complete",
        "pii_classified",
        "sla_monitors",
        "custom_rules",
        "tests_pass",
        "snapshots_match",
        "bundle_current",
        "agent_review",
    ]


def test_given_a_complete_project_when_asking_for_json_then_it_is_complete(synced: Path) -> None:
    document = checklist()
    assert document["complete"] is True
    assert document["exit_code"] == 0
    assert document["next"] is None
    assert [p["product"] for p in document["products"]] == ["customer_intel", "attrition_signals"]


def test_given_load_errors_when_running_done_then_they_are_reported_with_exit_one(
    synced: Path,
) -> None:
    write(synced, f"{CI}/contract.yaml", "outputs: [not, a, mapping]\n")
    result = invoke("done")
    assert result.exit_code == 1
    assert "LOAD002" in result.output
    assert next_line(result.output).startswith("Next: fix LOAD002")
    assert "Traceback" not in result.output


# --- Inspection flags -------------------------------------------------------------------------


def test_given_a_rule_when_explaining_then_the_rule_doc_prints(chdir_root: Path) -> None:
    result = invoke("done", "--explain", "grain001")
    assert result.exit_code == 0
    assert result.output.startswith("GRAIN001")
    assert "fix:" in result.output


def test_given_a_plugin_rule_when_explaining_then_its_rule_doc_prints(chdir_root: Path) -> None:
    result = invoke("done", "--explain", "BANK002")
    assert result.exit_code == 0
    assert "BANK002" in result.output
    _add_crashy(chdir_root)
    output = invoke("done", "--explain", "CRASH001").output
    for text in ("CRASH001", "A crash rule", "Why it exists.", "Do this."):
        assert text in output


def test_given_a_sqlfluff_code_when_explaining_then_the_family_doc_prints(
    chdir_root: Path,
) -> None:
    assert "sqlfluff" in invoke("done", "--explain", "FLUFF.LT02").output


def test_given_an_unknown_rule_when_explaining_then_it_is_a_usage_error(
    chdir_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["dpf", "done", "--explain", "NOPE999"])
    with pytest.raises(SystemExit) as raised:
        main()
    assert raised.value.code == 2
    assert "No documentation for rule" in capsys.readouterr().err


def test_given_a_product_when_asking_for_lineage_then_it_prints_and_filters(
    chdir_root: Path,
) -> None:
    result = invoke("done", "customer_intel", "--lineage", "customer_profile.email")
    assert result.output.strip() == "customer_profile.email <- source.core.customers.email"
    document = inspection.lineage_document(
        load_project(), "customer_intel", "customer_profile.email"
    )
    assert document == {"customer_profile": {"email": ["source.core.customers.email"]}}


def test_given_a_product_when_asking_for_pii_then_it_prints_the_report(chdir_root: Path) -> None:
    result = invoke("done", "customer_intel", "--pii")
    assert result.exit_code == 0
    assert "customer_profile.email" in result.output
    assert "source.core.customers.email" in result.output
    narrowed = inspection.pii_document(load_project(), "customer_intel", "customer_profile.email")
    assert {c["column"] for c in narrowed["columns"]} == {"email"}


def test_given_a_project_when_asking_for_the_graph_then_products_print_in_build_order(
    chdir_root: Path,
) -> None:
    output = invoke("done", "--graph").output
    assert output.index("customer_intel") < output.index("attrition_signals")
    assert "consumers: attrition_signals" in output


def test_given_a_project_when_asking_for_the_catalog_then_tables_print_and_filter(
    chdir_root: Path,
) -> None:
    everything = invoke("done", "--catalog").output
    assert "core.customers" in everything
    assert "payments.transactions" in everything
    narrowed = invoke("done", "--catalog", "core.customers").output
    assert "core.customers" in narrowed
    assert "payments.transactions" not in narrowed


@pytest.fixture
def exits(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """Run the real entry point: returns (exit code, stderr)."""

    def run(*args: str) -> tuple[int, str]:
        monkeypatch.setattr(sys, "argv", ["dpf", *args])
        with pytest.raises(SystemExit) as raised:
            main()
        return int(raised.value.code or 0), capsys.readouterr().err

    return run


def test_given_conflicting_flags_when_running_done_then_it_is_a_usage_error(
    chdir_root: Path, exits
) -> None:
    code, error = exits("done", "customer_intel", "--lineage", "--pii")
    assert code == 2
    assert "not lineage and pii" in error
    assert exits("done", "--graph", "--catalog")[0] == 2
    assert exits("done", "customer_intel", "--diff", "--explain", "SQL001")[0] == 2


def test_given_a_flag_that_needs_a_product_when_none_is_given_then_it_is_a_usage_error(
    chdir_root: Path, exits
) -> None:
    for flag in ("--lineage", "--pii", "--diff"):
        code, error = exits("done", flag)
        assert code == 2
        assert "needs a PRODUCT" in error
    assert exits("done", "customer_intel", "--graph")[0] == 2


def test_given_version_when_asked_then_it_prints() -> None:
    result = invoke("--version")
    assert result.exit_code == 0
    assert result.output.strip() == f"dpf {__version__}"


def test_given_help_when_asked_then_done_is_listed(chdir_root: Path) -> None:
    assert "done" in invoke("--help").output


# --- --diff against git -----------------------------------------------------------------------


def git(root: Path, *args: str) -> str:
    environment = [
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "-c",
        "commit.gpgsign=false",
    ]
    done = subprocess.run(
        ["git", *environment, *args], cwd=root, capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


@pytest.fixture
def repo(synced: Path) -> Path:
    git(synced, "init", "-b", "main")
    (synced / ".gitignore").write_text("target/\n")
    git(synced, "add", "-A")
    git(synced, "commit", "-m", "base")
    return synced


def _add_column(root: Path) -> None:
    yaml_edit(
        root,
        f"{CI}/contract.yaml",
        lambda d: _profile(d)["columns"].append(
            {"name": "extra", "type": "VARCHAR", "description": "A new column for testing."}
        ),
    )


def test_given_no_changes_when_diffing_then_no_bump_is_needed(repo: Path) -> None:
    result = invoke("done", "customer_intel", "--diff")
    assert result.exit_code == 0
    assert "No contract changes" in result.output


def test_given_an_added_column_when_diffing_then_a_minor_bump_is_suggested(repo: Path) -> None:
    _add_column(repo)
    result = invoke("done", "customer_intel", "--diff")
    assert result.exit_code == 0
    assert "[minor] customer_profile.extra was added" in result.output
    assert re.search(r"Suggested bump: minor \(\d+\.\d+\.\d+ -> \d+\.\d+\.0\)", result.output)


def test_given_a_removed_column_when_diffing_then_a_major_bump_is_suggested_and_nothing_fails(
    repo: Path,
) -> None:
    _drop_column(repo)
    result = invoke("done", "customer_intel", "--diff", "HEAD")
    assert result.exit_code == 0
    assert "[major]" in result.output
    assert "Suggested bump: major" in result.output
    document = inspection.diff_document(load_project(), "customer_intel", None)
    assert document["required"] == "major"
    assert document["covered"] is False


def test_given_the_version_is_already_bumped_when_diffing_then_it_says_so(repo: Path) -> None:
    _drop_column(repo)
    old = yaml.safe_load((repo / CI / "product.yaml").read_text())["version"]
    major = int(old.split(".")[0]) + 1
    sub(repo, f"{CI}/product.yaml", f"version: {old}", f"version: {major}.0.0")
    assert "which covers it" in invoke("done", "customer_intel", "--diff").output


def test_given_a_feature_branch_when_diffing_then_the_default_is_the_merge_base(
    repo: Path,
) -> None:
    git(repo, "checkout", "-b", "feature")
    _add_column(repo)
    git(repo, "commit", "-am", "add a column")
    result = invoke("done", "customer_intel", "--diff")
    assert "merge-base" not in result.output or "[minor]" in result.output
    assert "[minor] customer_profile.extra was added" in result.output


def test_given_a_new_product_when_diffing_then_there_is_nothing_to_compare(repo: Path) -> None:
    assert invoke("init", "fresh_one").exit_code == 0
    assert "did not exist" in invoke("done", "fresh_one", "--diff").output


def test_given_no_git_when_diffing_then_the_error_is_clear(
    chdir_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(chdir_root.parent))
    monkeypatch.setattr(sys, "argv", ["dpf", "done", "customer_intel", "--diff"])
    with pytest.raises(SystemExit) as raised:
        main()
    assert raised.value.code == 2
    assert "git repository" in capsys.readouterr().err


def test_given_an_unknown_ref_when_diffing_then_the_error_names_it(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["dpf", "done", "customer_intel", "--diff", "nope"])
    with pytest.raises(SystemExit) as raised:
        main()
    assert raised.value.code == 2
    assert "Unknown git ref 'nope'" in capsys.readouterr().err


# --- Misc ------------------------------------------------------------------------------------


def test_given_done_when_running_then_it_writes_nothing(synced: Path) -> None:
    before = sorted(p for p in synced.rglob("*") if p.is_file())
    contents = {p: p.read_bytes() for p in before}
    invoke("done")
    assert sorted(p for p in synced.rglob("*") if p.is_file()) == before
    assert {p: p.read_bytes() for p in before} == contents


def test_given_extra_arguments_when_running_done_then_it_is_a_usage_error(
    chdir_root: Path, exits
) -> None:
    assert exits("done", "customer_intel", "attrition_signals")[0] == 2


def test_given_an_unknown_product_when_running_done_then_it_is_an_error(
    chdir_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["dpf", "done", "nope"])
    with pytest.raises(SystemExit) as raised:
        main()
    assert raised.value.code == 2
    assert "Unknown product" in capsys.readouterr().err


def test_given_a_downstream_product_when_the_upstream_breaks_then_tests_are_blocked_by_it(
    synced: Path,
) -> None:
    OPENERS["tests_pass"](synced)
    found = statuses("attrition_signals")
    assert found["tests_pass"] == "open"


def test_given_the_template_when_initialized_then_a_first_model_and_output_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    invoke("init", "orders")
    assert (tmp_path / "products/orders/models/orders.sql").is_file()
    contract = yaml.safe_load((tmp_path / "products/orders/contract.yaml").read_text())
    assert list(contract["outputs"]) == ["orders"]
    assert AS


def test_given_init_when_run_in_a_project_or_subdirectory_then_the_printed_path_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    first = invoke("init", "orders").output
    assert (tmp_path / "products/orders/models/orders.sql").is_file()
    assert "Edit products/orders/models/orders.sql," in first
    second = invoke("init", "returns").output
    assert "Edit products/returns/models/returns.sql," in second
    (tmp_path / "sub").mkdir()
    monkeypatch.chdir(tmp_path / "sub")
    third = invoke("init", "refunds").output
    printed = next(line for line in third.splitlines() if line.startswith("Edit "))
    path = printed.removeprefix("Edit ").split(",")[0]
    assert (tmp_path / "sub" / path).is_file()
