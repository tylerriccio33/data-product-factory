"""The agent review gate: verifies an outside verdict. It never makes judgements itself."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from dpf.errors import FactoryError
from dpf.findings import Finding, GateKind, GateOutcome, Severity, Status
from dpf.hashing import hash_file
from dpf.plugins.api import Gate, GateContext
from dpf.review import (
    Rubric,
    build_packet,
    check_citations,
    load_verdict,
    review_steps,
    verdict_path,
)


class ReviewConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rubric: str


class AgentReviewGate(Gate):
    id = "review.agent"
    summary = "Verify a coding agent's verdict: bound to these inputs, complete, and cited"
    kind = GateKind.AGENTIC
    Config = ReviewConfig

    def extra_inputs(self, ctx: GateContext) -> object:
        path = verdict_path(ctx.product, ctx.config.rubric)
        return hash_file(path) if path.is_file() else None

    def _prior(self, ctx: GateContext) -> list[str]:
        from dpf.pipeline import effective_pipeline

        steps = review_steps(ctx.project, effective_pipeline(ctx.project))
        return steps[: steps.index(ctx.config.rubric)] if ctx.config.rubric in steps else []

    def run(self, ctx: GateContext) -> GateOutcome:
        rubric: Rubric = ctx.project.registry.rubric(ctx.config.rubric)
        product = ctx.product
        rel = verdict_path(product, rubric.id).relative_to(ctx.project.root).as_posix()
        command = f"dpf review packet {product.name} --step {rubric.id}"
        path = verdict_path(product, rubric.id)
        if not path.is_file():
            return GateOutcome(
                status=Status.PENDING,
                findings=[
                    ctx.finding(
                        "REVIEW001",
                        f"Waiting on the {rubric.id} review",
                        Severity.INFO,
                        file=rel,
                        hint=f"Run `{command}`, review it, and write the verdict to {rel}.",
                    )
                ],
                next_action=f"{command}  # then write {rel}",
            )
        try:
            verdict = load_verdict(path)
        except FactoryError as exc:
            return GateOutcome(findings=[ctx.finding("REVIEW003", str(exc), file=rel)])

        packet = build_packet(
            ctx.project, ctx.project_analysis, product.name, rubric, ctx.env, self._prior(ctx)
        )
        if verdict.packet_hash != packet["packet_hash"]:
            return GateOutcome(
                status=Status.PENDING,
                findings=[
                    ctx.finding(
                        "REVIEW002",
                        f"The {rubric.id} verdict reviewed different inputs and is now stale",
                        Severity.INFO,
                        file=rel,
                        hint=f"Run `{command}` and review again.",
                    )
                ],
                next_action=command,
            )

        findings = self._structure(ctx, rubric, verdict, rel)
        findings.extend(
            f.model_copy(update={"file": rel})
            for f in check_citations(verdict, packet["files"])
        )
        findings.extend(self._independence(ctx, rubric, verdict, rel))
        if verdict.decision == "request_changes":
            details = "; ".join(i.message for i in verdict.issues) or verdict.summary
            findings.append(
                ctx.finding("REVIEW009", f"{rubric.id} reviewer: {details}", file=rel)
            )
        return GateOutcome(
            findings=findings,
            metrics={
                "reviewer": verdict.reviewer.agent,
                "decision": verdict.decision,
            },
        )

    def _structure(
        self, ctx: GateContext, rubric: Rubric, verdict, rel: str
    ) -> list[Finding]:
        findings: list[Finding] = []
        answers = {c.id: c for c in verdict.criteria}
        for criterion in rubric.criteria:
            answer = answers.get(criterion.id)
            if answer is None:
                findings.append(
                    ctx.finding(
                        "REVIEW003", f"Criterion {criterion.id} was not answered", file=rel
                    )
                )
            elif (
                criterion.requires_citation
                and answer.result != "not_applicable"
                and not answer.citations
            ):
                findings.append(
                    ctx.finding(
                        "REVIEW003", f"Criterion {criterion.id} has no citations", file=rel
                    )
                )
        if verdict.decision == "approve":
            if any(c.result == "fail" for c in verdict.criteria):
                findings.append(
                    ctx.finding("REVIEW003", "Approved, yet a criterion failed", file=rel)
                )
            if any(i.severity == "blocker" for i in verdict.issues):
                findings.append(
                    ctx.finding("REVIEW003", "Approved, yet a blocker is open", file=rel)
                )
        return findings

    def _independence(
        self, ctx: GateContext, rubric: Rubric, verdict, rel: str
    ) -> list[Finding]:
        findings: list[Finding] = []
        for step in rubric.independent_of:
            path = verdict_path(ctx.product, step)
            if path.is_file():
                try:
                    other = load_verdict(path)
                except FactoryError:
                    continue
                if other.reviewer.session == verdict.reviewer.session:
                    findings.append(
                        ctx.finding(
                            "REVIEW008",
                            f"The {rubric.id} and {step} reviews came from the same session",
                            file=rel,
                            hint="Run this review in a fresh agent with no shared context.",
                        )
                    )
        return findings
