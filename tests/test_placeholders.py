"""Scaffold placeholders (DOC006), the example catalog `dpf init` writes, and DOC005."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from support import AS, CI, fast, findings_of, sub, write
from typer.testing import CliRunner

from dpf.cli import app

runner = CliRunner()
PRODUCT = "products/orders"


def invoke(*args: str):
    return runner.invoke(app, list(args))


@pytest.fixture
def fresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    assert invoke("init", "orders").exit_code == 0
    return tmp_path


def doc006(root: Path) -> list:
    return findings_of(fast(root), "DOC006")


def test_given_a_new_project_when_initialized_then_a_catalog_and_fixture_are_scaffolded(
    fresh: Path,
) -> None:
    factory = yaml.safe_load((fresh / "factory.yaml").read_text())
    assert factory["catalogs"]["example"]["path"] == "catalogs/example.yaml"
    catalog = yaml.safe_load((fresh / "catalogs/example.yaml").read_text())
    assert list(catalog["tables"]) == ["orders"]
    header = (fresh / "fixtures/example/orders.csv").read_text().splitlines()[0]
    assert header.split(",") == [c["name"] for c in catalog["tables"]["orders"]["columns"]]
    assert "source.example.orders" in (fresh / f"{PRODUCT}/models/orders.sql").read_text()


def test_given_an_existing_project_when_adding_a_product_then_catalogs_and_fixtures_are_untouched(
    fresh: Path,
) -> None:
    catalog = fresh / "catalogs/example.yaml"
    fixture = fresh / "fixtures/example/orders.csv"
    catalog.write_text("tables: {}\n")
    fixture.write_text("custom\n")
    factory = (fresh / "factory.yaml").read_text()
    assert invoke("init", "returns").exit_code == 0
    assert catalog.read_text() == "tables: {}\n"
    assert fixture.read_text() == "custom\n"
    assert (fresh / "factory.yaml").read_text() == factory
    assert sorted(p.name for p in (fresh / "catalogs").iterdir()) == ["example.yaml"]


def test_given_the_scaffold_when_linting_then_every_placeholder_is_a_doc006_error(
    fresh: Path,
) -> None:
    found = doc006(fresh)
    assert {f.file for f in found} == {
        f"{PRODUCT}/product.yaml",
        f"{PRODUCT}/contract.yaml",
        f"{PRODUCT}/docs/README.md",
    }
    assert all(f.line and f.severity.value == "error" for f in found)
    text = [f.message for f in found if f.file.endswith("product.yaml")]
    for word in ("owner", "domain", "description", "use case"):
        assert any(word in m for m in text), word


def test_given_the_scaffolded_example_catalog_when_consumed_then_doc006_ignores_it(
    fresh: Path,
) -> None:
    sub(fresh, f"{PRODUCT}/product.yaml", "sources: []", "sources: [example.orders]")
    assert not [f for f in doc006(fresh) if f.file.startswith("catalogs/")]
    assert "TODO(dpf)" not in (fresh / "catalogs/example.yaml").read_text()


def test_given_placeholder_use_cases_when_linting_then_doc005_is_not_satisfied(
    fresh: Path,
) -> None:
    run = fast(fresh)
    [finding] = findings_of(run, "DOC005")
    assert "0 real use case" in finding.message


def test_given_real_prose_with_the_word_todo_when_linting_then_it_is_not_a_placeholder(
    chdir_root: Path,
) -> None:
    sub(
        chdir_root,
        f"{CI}/docs/README.md",
        "## Limitations\n",
        "## Limitations\n\n- TODO: add refunds. A todo list of ideas lives elsewhere.\n",
    )
    assert not doc006(chdir_root)
    write(chdir_root, f"{CI}/extra.txt", "TODO(dpf)")
    assert not doc006(chdir_root)


def test_given_the_marker_in_the_readme_when_linting_then_it_is_reported_with_its_line(
    chdir_root: Path,
) -> None:
    sub(chdir_root, f"{CI}/docs/README.md", "## Limitations\n", "## Limitations\n\nTODO(dpf) x\n")
    [finding] = doc006(chdir_root)
    assert finding.file == f"{CI}/docs/README.md"
    assert (chdir_root / finding.file).read_text().splitlines()[finding.line - 1] == "TODO(dpf) x"


def test_given_a_marker_in_the_contract_when_linting_then_it_is_reported(
    chdir_root: Path,
) -> None:
    sub(
        chdir_root,
        f"{CI}/contract.yaml",
        "  customer_profile:\n",
        "  customer_profile:  # TODO(dpf)\n",
    )
    assert [f.file for f in doc006(chdir_root)] == [f"{CI}/contract.yaml"]


def test_given_a_consumed_example_catalog_when_running_done_then_it_stays_open_until_replaced(
    chdir_root: Path,
) -> None:
    write(
        chdir_root,
        "catalogs/core.yaml",
        "# TODO(dpf) example\n" + (chdir_root / "catalogs/core.yaml").read_text(),
    )
    from dpf.checklist import build_checklist
    from dpf.project import load_project

    document = build_checklist(load_project(), ["customer_intel"], None).to_dict()
    [docs] = [i for p in document["products"] for i in p["items"] if i["id"] == "docs_complete"]
    assert docs["status"] == "open"
    assert docs["findings"][0]["file"] == "catalogs/core.yaml"
    assert "catalogs/core.yaml" in document["next"]
    assert invoke("done", "customer_intel").exit_code == 1
    # A registered catalog that no product consumes is not reported.
    write(chdir_root, "catalogs/spare.yaml", "# TODO(dpf) unused\ntables: {}\n")
    sub(
        chdir_root,
        "factory.yaml",
        "catalogs:\n",
        "catalogs:\n  spare: {adapter: yaml, path: catalogs/spare.yaml}\n",
    )
    assert not [f for f in doc006(chdir_root) if f.file.endswith("spare.yaml")]


def test_given_the_rule_when_explaining_then_a_fix_is_printed(chdir_root: Path) -> None:
    result = invoke("done", "--explain", "DOC006")
    assert result.exit_code == 0
    assert "TODO(dpf)" in result.output
    assert AS
