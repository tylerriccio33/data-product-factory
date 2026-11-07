"""Shared helpers for the suite: copying the demo, editing it, and reading results."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import yaml

from dpf.findings import Finding, GateResult, Severity
from dpf.pipeline import PipelineRun, _applies, effective_pipeline, run_pipeline
from dpf.project import Project, load_project
from dpf.review import REVIEW_GATE, Citation, CriterionVerdict, Reviewer, Verdict, build_packet
from dpf.review import review_steps as _review_steps
from dpf.sql.analysis import ProjectAnalysis

REPO = Path(__file__).resolve().parent.parent
DEMO = REPO / "examples" / "banking"
CI = "products/customer_intel"
AS = "products/attrition_signals"


def copy_demo(destination: Path) -> Path:
    shutil.copytree(
        DEMO, destination, ignore=shutil.ignore_patterns(".dpf", "target", "__pycache__")
    )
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
    return run_pipeline(load(root), profile="fast", use_cache=False, **kwargs)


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


# --- Reviews ---------------------------------------------------------------------------------


def review_steps_for(project: Project, product: str) -> list[str]:
    """The rubrics that apply to a product, in pipeline order."""
    spec = project.products[product]
    pipeline = effective_pipeline(project)
    return [
        gate.with_["rubric"]
        for stage in pipeline.stages
        for gate in stage.gates
        if gate.uses == REVIEW_GATE and _applies(gate, spec)
    ]


def write_verdict(
    project: Project,
    product: str,
    rubric: str,
    *,
    session: str | None = None,
    decision: Literal["approve", "request_changes"] = "approve",
    skip_criteria: tuple[str, ...] = (),
    citation: Citation | None = None,
    packet_hash: str | None = None,
) -> Path:
    """Write a verdict that the review gate accepts, unless an option makes it defective."""
    from dpf.review import verdict_path

    spec = project.products[product]
    pipeline_steps = _review_steps(project, effective_pipeline(project))
    prior = pipeline_steps[: pipeline_steps.index(rubric)]
    definition = project.registry.rubric(rubric)
    packet = build_packet(
        project,
        ProjectAnalysis(project),
        product,
        definition,
        project.config.verify_environment,
        prior,
    )
    cite = citation or Citation(
        file=f"{spec.rel_dir}/product.yaml", line=1, quote=f"name: {product}"
    )
    verdict = Verdict(
        packet_hash=packet_hash or packet["packet_hash"],
        reviewer=Reviewer(agent="test-agent", session=session or f"session-{rubric}"),
        decision=decision,
        summary="Reviewed every criterion against the packet contents.",
        criteria=[
            CriterionVerdict(
                id=c.id,
                result="pass",
                reasoning="Read the cited lines and traced the logic by hand.",
                citations=[cite],
            )
            for c in definition.criteria
            if c.id not in skip_criteria
        ],
    )
    path = verdict_path(spec, rubric)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(verdict.model_dump_json(indent=2))
    return path


def approve_everything(root: Path, product: str) -> None:
    """Valid verdicts for every applicable review step, written in pipeline order."""
    project = load(root)
    for step in review_steps_for(project, product):
        write_verdict(project, product, step)
