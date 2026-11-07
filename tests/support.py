"""Shared helpers for the suite: copying the demo, editing it, and reading results."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from dpf.findings import Finding, GateResult, Severity
from dpf.pipeline import PipelineRun, run_pipeline
from dpf.project import Project, load_project

REPO = Path(__file__).resolve().parent.parent
DEMO = REPO / "examples" / "banking"
CI = "products/customer_intel"
AS = "products/attrition_signals"


def copy_demo(destination: Path) -> Path:
    shutil.copytree(DEMO, destination, ignore=shutil.ignore_patterns("target", "__pycache__"))
    return destination


# --- Editing a copied project ----------------------------------------------------------------


def sub(root: Path, relative: str, old: str, new: str, count: int = 1) -> None:
    """Replace text in a file, insisting that the edit really changes something."""
    path = root / relative
    text = path.read_text()
    assert text.count(old) == count, (
        f"{relative}: expected {count} of {old!r}, found {text.count(old)}"
    )
    path.write_text(text.replace(old, new))


def write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def remove(root: Path, relative: str) -> None:
    (root / relative).unlink()


def yaml_edit(root: Path, relative: str, change: Callable[[Any], None]) -> None:
    path = root / relative
    document = yaml.safe_load(path.read_text())
    change(document)
    path.write_text(yaml.safe_dump(document, sort_keys=False, width=100))


def add_model(root: Path, product_dir: str, name: str, sql: str) -> None:
    write(root, f"{product_dir}/models/{name}.sql", sql)


def column(output: dict, name: str) -> dict:
    return next(c for c in output["columns"] if c["name"] == name)


# --- Running and reading ---------------------------------------------------------------------


def load(root: Path) -> Project:
    return load_project(root)


def fast(root: Path, **kwargs: Any) -> PipelineRun:
    return run_pipeline(load(root), **kwargs)


def all_findings(run: PipelineRun) -> list[Finding]:
    return [*run.load_findings, *(f for r in run.results for f in r.findings)]


def rules(run: PipelineRun) -> set[str]:
    return {f.rule for f in all_findings(run)}


def result(run: PipelineRun, product: str, gate_id: str) -> GateResult:
    return next(r for r in run.results if r.product == product and r.gate_id == gate_id)


def findings_of(run: PipelineRun, rule: str) -> list[Finding]:
    return [f for f in all_findings(run) if f.rule == rule]


def errors(run: PipelineRun) -> list[Finding]:
    return [f for f in all_findings(run) if f.severity is Severity.ERROR and not f.waived_by]


def lint_reviews_too(root: Path) -> None:
    """The demo's `fast` profile leaves the review stage out. Put it back."""
    sub(root, "factory.yaml", "fast: [static, policy]", "fast: [static, policy, review]")
