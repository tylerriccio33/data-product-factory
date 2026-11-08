"""Runs every registered gate over products: needs, severity overrides, and final status.

Every check is a plugin, and every gate a plugin registers runs, in registration order (the
built-ins first). There is no separate pipeline configuration.
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import dataclass, field

from dpf.errors import ConfigError
from dpf.findings import Finding, GateKind, GateOutcome, GateResult, Severity, Status
from dpf.plugins.api import Gate, GateContext, PipelineEvent
from dpf.project import Project
from dpf.sql.analysis import ProjectAnalysis

# `dpf lint` is static: the DuckDB run and the agent-review stub are left to `dpf done`.
LINT_SKIPS = frozenset({GateKind.RUNTIME, GateKind.AGENTIC})
_BROKEN = {Status.FAILED, Status.ERRORED, Status.BLOCKED}


def _normalize(outcome: GateOutcome | Iterable[Finding]) -> GateOutcome:
    if isinstance(outcome, GateOutcome):
        return outcome
    return GateOutcome(findings=list(outcome))


def apply_policy(findings: list[Finding], severity: dict[str, Severity]) -> list[Finding]:
    """The `severity:` overrides from factory.yaml, applied to a gate's raw findings."""
    return [
        f.model_copy(update={"severity": severity[f.rule]}) if f.rule in severity else f
        for f in findings
    ]


def status_from(outcome: GateOutcome, findings: list[Finding]) -> Status:
    if outcome.status is Status.ERRORED:
        return Status.ERRORED
    failed = any(f.severity is Severity.ERROR for f in findings)
    if outcome.status is not None and outcome.status is not Status.FAILED and not failed:
        return outcome.status
    return Status.FAILED if failed else Status.PASSED


@dataclass
class PipelineRun:
    results: list[GateResult] = field(default_factory=list)
    load_findings: list[Finding] = field(default_factory=list)
    # Problems with the run itself, such as a hook that raised (HOOK001). They never change
    # `exit_code`.
    warnings: list[Finding] = field(default_factory=list)

    def for_product(self, product: str) -> list[GateResult]:
        return [r for r in self.results if r.product == product]

    @property
    def exit_code(self) -> int:
        """0 clean, 1 something is wrong."""
        if self.load_findings:
            return 1
        return 1 if any(r.status in _BROKEN for r in self.results) else 0


def _run_gate(gate: Gate, ctx: GateContext) -> GateOutcome:
    try:
        return _normalize(gate.run(ctx))
    except Exception as exc:  # a crashing plugin must never crash the factory or pass silently
        return GateOutcome(
            status=Status.ERRORED,
            findings=[
                Finding(
                    rule="GATE000",
                    severity=Severity.ERROR,
                    message=f"Gate {gate.id} crashed: {type(exc).__name__}: {exc}",
                    hint="This says nothing about the product. Fix the gate or its inputs.",
                )
            ],
        )


def run_pipeline(
    project: Project,
    products: list[str] | None = None,
    env: str | None = None,
    only_gates: set[str] | None = None,
    skip_kinds: frozenset[GateKind] = frozenset(),
) -> PipelineRun:
    env_name = env or project.config.verify_environment
    if env_name not in project.config.environments:
        raise ConfigError(f"Unknown environment {env_name!r}")
    run = PipelineRun(load_findings=list(project.load_findings))
    if run.load_findings:
        return run

    registry = project.registry
    gates = [
        (r.plugin, r.value())
        for gate_id, r in registry.gates.items()
        if r.value.kind not in skip_kinds and (only_gates is None or gate_id in only_gates)
    ]
    analysis = ProjectAnalysis(project)
    selected = products or project.topo_order
    for name in selected:
        if name not in project.products:
            raise ConfigError(f"Unknown product {name!r}. Known: {sorted(project.products)}")

    for name in [p for p in project.topo_order if p in selected]:
        product = project.products[name]
        statuses: dict[str, Status] = {}
        for plugin, gate in gates:
            result = GateResult(
                gate_id=gate.id, plugin=plugin, kind=gate.kind, product=name, status=Status.PASSED
            )
            blockers = [need for need in gate.needs if statuses.get(need) in _BROKEN]
            if blockers:
                result.status = Status.BLOCKED
                message = f"Blocked: needs {', '.join(blockers)}"
                result.findings = [Finding(rule="GATE001", severity=Severity.INFO, message=message)]
            else:
                ctx = GateContext(
                    project=project,
                    project_analysis=analysis,
                    product=product,
                    env=env_name,
                    gate_id=gate.id,
                )
                started = time.perf_counter()
                outcome = _run_gate(gate, ctx)
                result.duration_ms = int((time.perf_counter() - started) * 1000)
                result.metrics = outcome.metrics
                result.findings = apply_policy(outcome.findings, project.config.severity)
                result.status = status_from(outcome, result.findings)
            statuses[gate.id] = result.status
            run.results.append(result)
            run.warnings.extend(registry.emit(PipelineEvent.GATE_FINISHED, result))
    run.warnings.extend(registry.emit(PipelineEvent.PIPELINE_FINISHED, run))
    return run
