"""Model review by an agent. Reviews are not built yet, so each gate is a stub CI step: it checks
that its rubric exists, then reports that no review ran. It never passes and never fails.

Options: `rubrics`, the rubric ids to review against, one gate `review.<id>` each (default none).
Rubrics come from `add_rubric`; `semantic` and `adversarial` are built in.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from dpf.plugins import (
    API_VERSION,
    Criterion,
    Gate,
    GateContext,
    GateKind,
    GateOutcome,
    Registry,
    Rubric,
    RuleDoc,
    Severity,
    Status,
)

DPF_API_VERSION = API_VERSION


class ReviewOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rubrics: list[str] = Field(default_factory=list)


class AgentReviewGate(Gate):
    kind = GateKind.AGENTIC
    rubric = ""

    def run(self, ctx: GateContext) -> GateOutcome:
        rubric = ctx.project.registry.rubric(self.rubric)  # unknown rubrics raise
        message = f"Review {rubric.id!r} is a stub: no agent review ran"
        return GateOutcome(
            status=Status.SKIPPED, findings=[ctx.finding("REVIEW001", message, Severity.INFO)]
        )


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
)


def register(registry: Registry, options: dict[str, Any]) -> None:
    registry.add_rubric(SEMANTIC_RUBRIC)
    registry.add_rubric(ADVERSARIAL_RUBRIC)
    registry.add_rule_doc(
        RuleDoc("REVIEW001", "Agent reviews are not implemented: this step reported nothing")
    )
    for rubric in ReviewOptions.model_validate(options).rubrics:
        attrs = {"id": f"review.{rubric}", "summary": f"Stub: {rubric} review", "rubric": rubric}
        registry.add_gate(type(f"AgentReviewGate[{rubric}]", (AgentReviewGate,), attrs))
