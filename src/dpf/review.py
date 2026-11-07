"""Review rubrics: the questions an agent review will answer. Reviews are not run yet; the
`review.agent` gate is a stub that only checks that its rubric exists."""

from __future__ import annotations

from pydantic import BaseModel


class Criterion(BaseModel):
    id: str
    question: str
    requires_citation: bool = True


class Rubric(BaseModel):
    id: str
    title: str
    instructions: str
    criteria: list[Criterion]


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
