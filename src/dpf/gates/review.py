"""The agent review gate. Agent reviews are not built yet, so this is a stub CI step: it checks
that the rubric exists, then reports that no review ran. It never passes and never fails."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from dpf.findings import GateKind, GateOutcome, Severity, Status
from dpf.plugins.api import CoreGateContext, Gate


class ReviewConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rubric: str


class AgentReviewGate(Gate):
    id = "review.agent"
    summary = "Stub: agent reviews are not implemented, so nothing is reviewed"
    kind = GateKind.AGENTIC
    Config = ReviewConfig

    def run(self, ctx: CoreGateContext) -> GateOutcome:
        rubric = ctx.project.registry.rubric(ctx.config.rubric)  # unknown rubrics raise
        return GateOutcome(
            status=Status.SKIPPED,
            findings=[
                ctx.finding(
                    "REVIEW001",
                    f"Review {rubric.id!r} is a stub: no agent review ran",
                    Severity.INFO,
                )
            ],
        )
