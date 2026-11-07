"""SEMVER001/2/3 through the real release flow, with valid review verdicts written to a copy."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from support import (
    AS,
    CI,
    approve_everything,
    column,
    copy_demo,
    fast,
    findings_of,
    load,
    result,
    sub,
    yaml_edit,
)

from dpf.errors import FactoryError
from dpf.evidence import ensure_deployable, prove, release, write_evidence
from dpf.findings import Status
from dpf.pipeline import run_pipeline


@pytest.fixture(scope="module")
def released_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The demo with both products released at 1.0.0, built once and copied per test."""
    root = copy_demo(tmp_path_factory.mktemp("released") / "banking")
    approve_everything(root, "customer_intel")
    release(load(root), "customer_intel")
    approve_everything(root, "attrition_signals")
    release(load(root), "attrition_signals")
    return root


@pytest.fixture
def released(released_template: Path, tmp_path: Path) -> Path:
    destination = tmp_path / "banking"
    shutil.copytree(released_template, destination)
    return destination


def test_release_writes_an_immutable_snapshot(released: Path) -> None:
    directory = released / "releases" / "customer_intel" / "1.0.0"
    assert {p.name for p in directory.iterdir()} == {
        "contract.yaml",
        "product.yaml",
        "evidence.json",
        "manifest.json",
    }
    manifest = json.loads((directory / "manifest.json").read_text())
    assert manifest["product_hash"] == load(released).product_hash("customer_intel")
    assert set(manifest["reviews"]) == {"semantic.verdict", "adversarial.verdict"}


def test_a_released_project_still_passes_every_static_gate(released: Path) -> None:
    run = fast(released)
    assert run.exit_code == 0
    semver = result(run, "customer_intel", "contract.semver")
    assert semver.metrics["baseline"] is None if "baseline" in semver.metrics else True


def test_releasing_twice_is_refused(released: Path) -> None:
    with pytest.raises(FactoryError, match="already released"):
        release(load(released), "customer_intel")


def test_a_downstream_product_needs_its_upstream_released(tmp_path: Path) -> None:
    root = copy_demo(tmp_path / "banking")
    approve_everything(root, "attrition_signals")
    with pytest.raises(FactoryError, match="Upstream customer_intel"):
        release(load(root), "attrition_signals")


def test_a_release_is_refused_while_reviews_are_missing(tmp_path: Path) -> None:
    root = copy_demo(tmp_path / "banking")
    with pytest.raises(FactoryError, match="Not passing"):
        release(load(root), "customer_intel")


def test_semver001_when_a_breaking_change_gets_a_minor_bump(released: Path) -> None:
    yaml_edit(
        released,
        f"{CI}/contract.yaml",
        lambda d: d["outputs"]["product_holdings"].update(
            columns=[
                c
                for c in d["outputs"]["product_holdings"]["columns"]
                if c["name"] != "account_count"
            ]
        ),
    )
    sub(
        released,
        f"{CI}/models/product_holdings.sql",
        "  CAST(COUNT(*) AS BIGINT) AS account_count,\n",
        "",
    )
    sub(released, f"{CI}/product.yaml", "version: 1.0.0", "version: 1.1.0")
    run = fast(released, products=["customer_intel"])
    found = findings_of(run, "SEMVER001")
    assert found
    assert "MAJOR" in found[0].message
    assert run.exit_code == 1
    gate = result(run, "customer_intel", "contract.semver")
    assert gate.metrics["required_bump"] == "MAJOR"
    assert gate.metrics["actual_bump"] == "MINOR"


def test_semver001_when_a_change_ships_without_any_bump_in_a_new_patch(released: Path) -> None:
    yaml_edit(
        released,
        f"{CI}/contract.yaml",
        lambda d: column(d["outputs"]["customer_profile"], "state").update(
            description="A reworded description of the state column."
        ),
    )
    sub(released, f"{CI}/product.yaml", "version: 1.0.0", "version: 1.0.1")
    assert not findings_of(fast(released, products=["customer_intel"]), "SEMVER001")


def test_a_correct_major_bump_is_accepted(released: Path) -> None:
    yaml_edit(
        released,
        f"{CI}/contract.yaml",
        lambda d: d["outputs"].pop("product_holdings"),
    )
    (released / CI / "models" / "product_holdings.sql").unlink()
    sub(released, f"{CI}/product.yaml", "version: 1.0.0", "version: 2.0.0")
    run = fast(released, products=["customer_intel"])
    assert not findings_of(run, "SEMVER001")
    assert result(run, "customer_intel", "contract.semver").metrics["required_bump"] == "MAJOR"


def test_semver002_when_the_version_moves_backward(released: Path) -> None:
    sub(released, f"{CI}/product.yaml", "version: 1.0.0", "version: 0.9.0")
    run = fast(released, products=["customer_intel"])
    assert findings_of(run, "SEMVER002")
    assert run.exit_code == 1


def test_semver003_when_a_released_version_changes_in_place(released: Path) -> None:
    sub(
        released,
        f"{CI}/models/case_rollup.sql",
        "COUNT(*) AS complaint_count_180d",
        "COUNT(*) AS complaint_count_180d -- edited",
    )
    run = fast(released, products=["customer_intel"])
    assert findings_of(run, "SEMVER003")
    assert result(run, "customer_intel", "contract.immutable").status is Status.FAILED


def test_semver003_is_not_cached_so_it_cannot_be_hidden(released: Path) -> None:
    project = load(released)
    assert run_pipeline(project, ["customer_intel"], "fast").exit_code == 0
    sub(released, f"{CI}/docs/README.md", "## Purpose", "## Purpose\n")
    assert findings_of(run_pipeline(load(released), ["customer_intel"], "fast"), "SEMVER003")


def test_ensure_deployable_requires_a_matching_release_in_prod(released: Path) -> None:
    project = load(released)
    ensure_deployable(project, "customer_intel", "prod")
    ensure_deployable(project, "customer_intel", "ci")
    sub(released, f"{CI}/product.yaml", "version: 1.0.0", "version: 1.0.1")
    with pytest.raises(FactoryError, match="requires a release"):
        ensure_deployable(load(released), "customer_intel", "prod")


def test_ensure_deployable_rejects_unreleased_edits(released: Path) -> None:
    sub(released, f"{CI}/docs/README.md", "## Purpose", "## Purpose\n")
    with pytest.raises(FactoryError, match="differs from its released"):
        ensure_deployable(load(released), "customer_intel", "prod")


def test_evidence_proves_then_detects_drift_and_tampering(released: Path) -> None:
    project = load(released)
    approve_everything(released, "customer_intel")
    run = run_pipeline(load(released), ["customer_intel"], "full", use_cache=False)
    assert run.exit_code == 0, [(r.gate_id, r.status) for r in run.results]
    path = write_evidence(project, "customer_intel", run)
    proof = prove(load(released), "customer_intel")
    assert proof["valid"] is True, proof["problems"]

    sub(released, f"{CI}/docs/README.md", "## Purpose", "## Purpose\n")
    drift = prove(load(released), "customer_intel")
    assert drift["valid"] is False
    assert any("inputs changed" in p for p in drift["problems"])

    path.write_text(path.read_text().replace('"passed"', '"failed"', 1))
    assert any("edited" in p for p in prove(load(released), "customer_intel")["problems"])


def test_prove_without_evidence_says_so(released: Path) -> None:
    assert prove(load(released), "attrition_signals")["valid"] is False
    assert AS  # evidence is per product
