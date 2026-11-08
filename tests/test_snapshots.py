"""Snapshots, compared inside runtime.duckdb: match, mismatch, missing, and the update flag."""

from __future__ import annotations

import shutil
from decimal import Decimal
from pathlib import Path

from support import CI, load, sub
from typer.testing import CliRunner

from dpf.cli import app
from dpf.runtime.runner import run_on_duckdb
from dpf.runtime.snapshots import NULL, format_value
from dpf.sql.analysis import ProjectAnalysis

cli = CliRunner()
PROFILE = f"{CI}/snapshots/customer_profile.csv"


def findings(root: Path, product: str = "customer_intel") -> list:
    project = load(root)
    report = run_on_duckdb(project, ProjectAnalysis(project), product, "ci")
    return [i for i in report.all_issues if i.phase == "snapshot"]


def test_given_committed_snapshots_when_compared_then_there_are_no_findings(root: Path) -> None:
    assert findings(root) == []
    assert findings(root, "attrition_signals") == []


def test_given_a_changed_fixture_when_compared_then_snap001_shows_the_differing_rows(
    root: Path,
) -> None:
    sub(root, "fixtures/core/customers.csv", "Ada Okafor", "Ada Okafor-X")
    [found] = findings(root)
    assert found.rule == "SNAP001"
    assert found.file == PROFILE
    assert "Okafor-X" in found.message
    assert "Missing" in found.message


def test_given_a_deleted_snapshot_when_compared_then_snap002_names_the_file(root: Path) -> None:
    (root / PROFILE).unlink()
    [found] = findings(root)
    assert found.rule == "SNAP002"
    assert PROFILE in found.message


def test_given_a_mismatch_when_testing_then_the_exit_code_is_one(root: Path, monkeypatch) -> None:
    monkeypatch.chdir(root)
    sub(root, "fixtures/core/customers.csv", "Ada Okafor", "Ada Okafor-X")
    result = cli.invoke(app, ["test", "customer_intel"])
    assert result.exit_code == 1
    assert "SNAP001" in result.output


def test_given_update_flag_when_testing_then_snapshots_are_written_and_then_match(
    root: Path, monkeypatch
) -> None:
    monkeypatch.chdir(root)
    shutil.rmtree(root / CI / "snapshots")
    sub(root, "fixtures/core/customers.csv", "Ada Okafor", "Ada Okafor-X")
    assert cli.invoke(app, ["test", "customer_intel"]).exit_code == 1  # a plain run writes nothing
    assert not (root / PROFILE).exists()
    result = cli.invoke(app, ["test", "customer_intel", "--update-snapshots"])
    assert result.exit_code == 0, result.output
    text = (root / PROFILE).read_text()
    assert "Ada Okafor-X" in text
    assert findings(root) == []


def test_given_the_same_run_twice_when_updating_then_the_files_are_byte_identical(
    root: Path, monkeypatch
) -> None:
    monkeypatch.chdir(root)
    before = {p.name: p.read_bytes() for p in (root / CI / "snapshots").glob("*.csv")}
    assert cli.invoke(app, ["test", "customer_intel", "--update-snapshots"]).exit_code == 0
    assert before == {p.name: p.read_bytes() for p in (root / CI / "snapshots").glob("*.csv")}


def test_given_the_snapshot_gate_in_a_pipeline_when_a_snapshot_is_missing_then_it_fails(
    root: Path,
) -> None:
    from dpf.findings import Status
    from dpf.pipeline import run_pipeline

    (root / PROFILE).unlink()
    run = run_pipeline(load(root), ["customer_intel"], "ci", {"runtime.duckdb"})
    [result] = [
        r for r in run.results if r.gate_id == "runtime.duckdb" and r.product == "customer_intel"
    ]
    assert result.status is Status.FAILED
    assert "SNAP002" in {f.rule for f in result.findings}


def test_given_values_when_formatted_then_the_text_is_stable() -> None:
    from datetime import date, datetime

    assert format_value(None) == NULL == "\\N"
    assert format_value(Decimal("12.50")) == "12.50"
    assert format_value(True) == "true"
    assert format_value(0.1 + 0.2) == "0.3"
    assert format_value(datetime(2025, 6, 1, 0, 0)) == "2025-06-01 00:00:00"
    assert format_value(date(2025, 6, 1)) == "2025-06-01"
