"""Partially deterministic review. An outside agent supplies the judgement; the factory proves
the judgement is about this exact code, covers the whole rubric, and rests on real evidence."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from dpf.codegen import compile_product, render_bundle
from dpf.contracts import diff_contracts
from dpf.errors import FactoryError
from dpf.findings import Finding, Severity
from dpf.hashing import digest, hash_bytes
from dpf.models import Strict
from dpf.project import REVIEWS_DIR, Product, Project
from dpf.sql.analysis import ProjectAnalysis

REVIEW_GATE = "review.agent"


class Criterion(BaseModel):
    id: str
    question: str
    requires_citation: bool = True


class Rubric(BaseModel):
    id: str
    title: str
    instructions: str
    criteria: list[Criterion]
    # Earlier steps whose reviewer session must differ from this one's.
    independent_of: list[str] = Field(default_factory=list)


SEMANTIC_RUBRIC = Rubric(
    id="semantic",
    title="Business semantics review",
    instructions=(
        "Judge whether this data product means what its contract and documentation say. Read "
        "the SQL as a domain expert would. Static gates have already proven the mechanics, so "
        "spend your attention on definitions, boundary conditions, and misleading names."
    ),
    criteria=[
        Criterion(
            id="definitions",
            question="Does each metric's SQL compute what its name and description promise?",
        ),
        Criterion(
            id="boundaries",
            question="Are time windows, status filters, and sign conventions correct at the edges?",
        ),
        Criterion(
            id="use_cases",
            question="Can each declared use case really be served by the published columns?",
        ),
        Criterion(
            id="docs",
            question="Would a new consumer avoid misusing this product from its docs alone?",
        ),
    ],
)

ADVERSARIAL_RUBRIC = Rubric(
    id="adversarial",
    title="Adversarial logic review",
    instructions=(
        "Try to break the product by reading the generated SQL. Nothing has been run, so invent "
        "concrete rows that would produce a wrong answer, and trace them through the SQL by "
        "hand. Look for dropped entities, double counting, and values that would pass every "
        "generated check but could not be true."
    ),
    criteria=[
        Criterion(
            id="completeness",
            question="Trace an entity with no activity: does it appear, with sensible values?",
        ),
        Criterion(
            id="reconciliation",
            question="Trace rows through each join and aggregate: can anything be double counted?",
        ),
        Criterion(
            id="check_gaps",
            question="What plausible bad data would pass every generated check in 03_checks.sql?",
        ),
    ],
    independent_of=["semantic"],
)


class Reviewer(Strict):
    agent: str
    # Identifies the run, so that independence between review steps can be enforced.
    session: str
    model: str | None = None


class Citation(Strict):
    file: str
    line: int
    # Copied from the cited line: the factory checks that it is really there.
    quote: str


class CriterionVerdict(Strict):
    id: str
    result: Literal["pass", "fail", "not_applicable"]
    reasoning: str = Field(min_length=20)
    citations: list[Citation] = Field(default_factory=list)


class ReviewIssue(Strict):
    severity: Literal["blocker", "major", "minor"]
    message: str
    file: str | None = None
    line: int | None = None


class Verdict(Strict):
    packet_hash: str
    reviewer: Reviewer
    decision: Literal["approve", "request_changes"]
    summary: str = Field(min_length=20)
    criteria: list[CriterionVerdict]
    issues: list[ReviewIssue] = Field(default_factory=list)


def verdict_path(product: Product, rubric: str) -> Path:
    return product.directory / REVIEWS_DIR / f"{rubric}.verdict.json"


def review_steps(project: Project, pipeline: Any) -> list[str]:
    """Rubric ids in pipeline order, which is also the order reviews must happen in."""
    return [
        gate.with_["rubric"]
        for stage in pipeline.stages
        for gate in stage.gates
        if gate.uses == REVIEW_GATE
    ]


def _packet_files(
    project: Project, analysis: ProjectAnalysis, product: Product, env: str
) -> dict[str, str]:
    files = {
        path.relative_to(project.root).as_posix(): path.read_text()
        for path in product.source_files()
    }
    bundle = render_bundle(
        project, analysis, compile_product(project, analysis, product.name, env)
    )
    for name in ("02_build.sql", "03_checks.sql"):
        files[f"<generated>/{name}"] = bundle[name]
    for dependency in product.spec.consumes.products:
        upstream = project.products.get(dependency.product)
        if upstream:
            path = upstream.directory / "contract.yaml"
            files[path.relative_to(project.root).as_posix()] = path.read_text()
    return files


def build_packet(
    project: Project,
    analysis: ProjectAnalysis,
    name: str,
    rubric: Rubric,
    env: str,
    prior_steps: list[str],
) -> dict[str, Any]:
    """Everything a reviewer needs. Hashed, so a verdict can only ever apply to these inputs."""
    product = project.products[name]
    product_analysis = analysis.of(name)
    baseline = project.baseline_version(name, product.spec.version)
    changes: list[dict[str, str]] = []
    if baseline:
        old = project.released_contract(name, baseline)
        if old:
            changes = [
                {"bump": c.bump.name, "message": c.message}
                for c in diff_contracts(old, product.contract)
            ]
    prior: dict[str, str | None] = {}
    for step in prior_steps:
        path = verdict_path(product, step)
        prior[step] = hash_bytes(path.read_bytes()) if path.is_file() else None
    hashed = {
        "product": name,
        "version": product.spec.version,
        "rubric": rubric.model_dump(mode="json"),
        "files": _packet_files(project, analysis, product, env),
        "lineage": {
            output: {
                column: sorted(str(ref) for ref in refs)
                for column, refs in product_analysis.lineage.get(output, {}).items()
            }
            for output in product.contract.outputs
        },
        "contract_changes": changes,
        "baseline_version": baseline,
        "prior_verdicts": prior,
        "closure_hash": project.closure_hash(name),
    }
    return {
        "packet_hash": digest(hashed),
        **hashed,
        "verdict_path": verdict_path(product, rubric.id).relative_to(project.root).as_posix(),
        "verdict_schema": Verdict.model_json_schema(),
    }


def check_citations(verdict: Verdict, files: dict[str, str]) -> list[Finding]:
    """Reject citations that don't exist: the mechanical defense against invented evidence."""
    findings: list[Finding] = []
    for criterion in verdict.criteria:
        for citation in criterion.citations:
            text = files.get(citation.file)
            if text is None:
                findings.append(
                    Finding(
                        rule="REVIEW004",
                        severity=Severity.ERROR,
                        message=(
                            f"Criterion {criterion.id} cites a file outside the packet: "
                            f"{citation.file}"
                        ),
                    )
                )
                continue
            lines = text.splitlines()
            start = max(citation.line - 3, 0)
            window = "\n".join(lines[start : citation.line + 2])
            if not citation.quote.strip() or citation.quote.strip() not in window:
                findings.append(
                    Finding(
                        rule="REVIEW005",
                        severity=Severity.ERROR,
                        message=(
                            f"Criterion {criterion.id} quotes text not found near "
                            f"{citation.file}:{citation.line}: {citation.quote!r}"
                        ),
                    )
                )
    return findings


def load_verdict(path: Path) -> Verdict:
    try:
        return Verdict.model_validate(json.loads(path.read_text()))
    except (ValidationError, json.JSONDecodeError) as exc:
        raise FactoryError(f"Verdict {path} is invalid: {exc}") from exc
