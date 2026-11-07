"""Runs configured gates over products: planning, caching, waivers, and final status."""

from __future__ import annotations

import json
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date

import sqlglot
from pydantic import BaseModel, ValidationError

from dpf import __version__
from dpf.errors import ConfigError
from dpf.findings import Finding, GateKind, GateOutcome, GateResult, Severity, Status
from dpf.hashing import digest
from dpf.models import GateConfig, PipelineConfig, StageConfig
from dpf.plugins.api import Gate, GateContext, InputScope, PipelineEvent
from dpf.project import Product, Project
from dpf.sql.analysis import ProductAnalysis, ProjectAnalysis

FAST_PROFILE = "fast"
FULL_PROFILE = "full"


def default_pipeline() -> PipelineConfig:
    def gate(uses: str, **extra) -> GateConfig:
        return GateConfig(uses=uses, **extra)

    return PipelineConfig(
        stages=[
            StageConfig(
                name="static",
                continue_on_failure=False,
                gates=[
                    gate("sql.lint"),
                    gate("contract.schema", needs=["sql.lint"]),
                    gate("codegen.verify", needs=["contract.schema"]),
                    gate("lineage.policy", needs=["sql.lint"]),
                    gate("grain.proof", needs=["sql.lint"]),
                    gate("sla.budget"),
                    gate("docs.coverage"),
                    gate("contract.semver"),
                    gate("contract.immutable"),
                    gate("contract.consumers"),
                    gate("docs.examples", needs=["sql.lint"]),
                    gate("sql.fluff"),
                ],
            ),
            StageConfig(
                name="review",
                gates=[
                    GateConfig(
                        uses="review.agent", id="review.semantic", with_={"rubric": "semantic"}
                    ),
                    GateConfig(
                        uses="review.agent",
                        id="review.adversarial",
                        with_={"rubric": "adversarial"},
                        needs=["review.semantic"],
                    ),
                ],
            ),
        ],
        profiles={FAST_PROFILE: ["static"], FULL_PROFILE: ["static", "review"]},
    )


def effective_pipeline(project: Project) -> PipelineConfig:
    return project.config.pipeline or default_pipeline()


@dataclass
class PlannedGate:
    stage: StageConfig
    config: GateConfig
    gate: Gate
    validated: BaseModel


def plan_pipeline(project: Project, profile: str = FULL_PROFILE) -> list[PlannedGate]:
    """Validate the whole pipeline before running anything, so config errors surface first."""
    pipeline = effective_pipeline(project)
    names = {stage.name for stage in pipeline.stages}
    if profile == FULL_PROFILE and FULL_PROFILE not in pipeline.profiles:
        selected = names
    elif profile not in pipeline.profiles:
        known = ", ".join(sorted(pipeline.profiles)) or "(none)"
        raise ConfigError(f"Unknown pipeline profile {profile!r}. Defined: {known}")
    else:
        selected = set(pipeline.profiles[profile])
        unknown = selected - names
        if unknown:
            raise ConfigError(f"Profile {profile!r} names unknown stages: {sorted(unknown)}")

    planned: list[PlannedGate] = []
    seen: set[str] = set()
    for stage in pipeline.stages:
        for config in stage.gates:
            gate_id = config.gate_id
            if gate_id in seen:
                raise ConfigError(f"Duplicate gate id {gate_id!r}: give one an explicit id")
            for need in config.needs:
                if need not in seen:
                    raise ConfigError(
                        f"Gate {gate_id!r} needs {need!r}, which must be an earlier gate"
                    )
            seen.add(gate_id)
            gate_type = project.registry.gate(config.uses)
            try:
                validated = gate_type.Config.model_validate(config.with_)
            except ValidationError as exc:
                raise ConfigError(f"Gate {gate_id!r} has invalid `with` config: {exc}") from exc
            if stage.name in selected:
                planned.append(PlannedGate(stage, config, gate_type(), validated))
    return planned


def _applies(config: GateConfig, product: Product) -> bool:
    if config.products is not None and product.name not in config.products:
        return False
    return config.tags is None or bool(set(config.tags) & set(product.spec.tags))


def toolchain() -> dict[str, str]:
    return {"dpf": __version__, "sqlglot": sqlglot.__version__}


def scope_identity(ctx: GateContext, scope: InputScope) -> dict[str, str]:
    if scope is InputScope.PROJECT:
        return {"project": ctx.project.project_hash()}
    return {"closure": ctx.project.closure_hash(ctx.product.name)}


def fingerprint(planned: PlannedGate, ctx: GateContext) -> str:
    """The identity of a gate's answer. Same fingerprint, same result, so it may be replayed."""
    gate = planned.gate
    return digest(
        {
            "gate": gate.id,
            "product": ctx.product.name,
            "gate_version": gate.version,
            "config": planned.validated.model_dump(mode="json"),
            "inputs": scope_identity(ctx, gate.scope),
            "extra": gate.extra_inputs(ctx),
            "env": ctx.env,
            "plugins": ctx.project.registry.identity,
            "toolchain": toolchain(),
        }
    )


class ResultCache:
    def __init__(self, project: Project, enabled: bool) -> None:
        self.directory = project.state_dir / "cache"
        self.enabled = enabled

    def get(self, key: str) -> GateOutcome | None:
        path = self.directory / f"{key}.json"
        if not self.enabled or not path.is_file():
            return None
        try:
            return GateOutcome.model_validate_json(path.read_text())
        except ValidationError:
            return None

    def put(self, key: str, outcome: GateOutcome) -> None:
        if self.enabled:
            self.directory.mkdir(parents=True, exist_ok=True)
            (self.directory / f"{key}.json").write_text(outcome.model_dump_json())


def _normalize(outcome: GateOutcome | Iterable[Finding]) -> GateOutcome:
    if isinstance(outcome, GateOutcome):
        return outcome
    return GateOutcome(findings=list(outcome))


def apply_policy(
    findings: list[Finding], config: GateConfig, product: Product, today: date
) -> tuple[list[Finding], set[int]]:
    """Severity overrides and waivers run after the cache, so policy changes need no re-run."""
    used: set[int] = set()
    output: list[Finding] = []
    for finding in findings:
        current = finding
        override = config.severity.get(current.rule)
        if override is not None:
            current = current.model_copy(update={"severity": override})
        for index, waiver in enumerate(product.waivers):
            if waiver.rule != current.rule or waiver.expires < today:
                continue
            if waiver.match and waiver.match not in current.message:
                continue
            current = current.model_copy(
                update={"waived_by": f"{waiver.owner}: {waiver.reason} (until {waiver.expires})"}
            )
            used.add(index)
            break
        output.append(current)
    return output, used


def status_from(outcome: GateOutcome, findings: list[Finding]) -> Status:
    if outcome.status is Status.ERRORED:
        return Status.ERRORED
    if outcome.status is not None and outcome.status is not Status.FAILED:
        unwaived_errors = [f for f in findings if f.severity is Severity.ERROR and not f.waived_by]
        if unwaived_errors:
            return Status.FAILED
        return outcome.status
    failed = any(f.severity is Severity.ERROR and not f.waived_by for f in findings)
    return Status.FAILED if failed else Status.PASSED


@dataclass
class PipelineRun:
    results: list[GateResult] = field(default_factory=list)
    load_findings: list[Finding] = field(default_factory=list)
    profile: str = FULL_PROFILE

    def for_product(self, product: str) -> list[GateResult]:
        return [r for r in self.results if r.product == product]

    @property
    def next_actions(self) -> list[str]:
        return [
            f"{r.product}/{r.gate_id}: {r.next_action}"
            for r in self.results
            if r.next_action and r.status is Status.PENDING
        ]

    @property
    def exit_code(self) -> int:
        """0 proven, 1 something is wrong, 3 only waiting on reviews, which isn't an error."""
        if self.load_findings:
            return 1
        statuses = {r.status for r in self.results}
        if statuses & {Status.FAILED, Status.ERRORED}:
            return 1
        if Status.PENDING in statuses:
            return 3
        return 1 if Status.BLOCKED in statuses else 0


def _context(
    project: Project,
    product: Product,
    analysis: ProductAnalysis,
    project_analysis: ProjectAnalysis,
    planned: PlannedGate,
    env: str,
) -> GateContext:
    return GateContext(
        project=project,
        product=product,
        analysis=analysis,
        project_analysis=project_analysis,
        config=planned.validated,
        gate_id=planned.config.gate_id,
        env=env,
    )


def _run_gate(
    planned: PlannedGate, ctx: GateContext, cache: ResultCache
) -> tuple[GateResult, GateOutcome]:
    gate = planned.gate
    started = time.perf_counter()
    key = ""
    try:
        key = fingerprint(planned, ctx)
        cacheable = gate.cacheable(ctx)
        cached = cache.get(key) if cacheable else None
        was_cached = cached is not None
        if cached is not None:
            outcome = cached
        else:
            outcome = _normalize(gate.run(ctx))
            if cacheable:
                cache.put(key, outcome)
    except Exception as exc:  # a crashing plugin must never crash the factory or pass silently
        outcome = GateOutcome(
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
        was_cached = False
    result = GateResult(
        gate_id=planned.config.gate_id,
        uses=planned.config.uses,
        kind=gate.kind,
        product=ctx.product.name,
        status=Status.PASSED,
        metrics=outcome.metrics,
        fingerprint=key,
        cached=was_cached,
        duration_ms=int((time.perf_counter() - started) * 1000),
        stage=planned.stage.name,
        next_action=outcome.next_action,
    )
    return result, outcome


def run_pipeline(
    project: Project,
    products: list[str] | None = None,
    profile: str = FULL_PROFILE,
    env: str | None = None,
    use_cache: bool = True,
    only_gates: set[str] | None = None,
) -> PipelineRun:
    env_name = env or project.config.verify_environment
    environment = project.config.environments.get(env_name)
    if environment is None:
        raise ConfigError(f"Unknown environment {env_name!r}")
    plan = plan_pipeline(project, profile)
    run = PipelineRun(load_findings=list(project.load_findings), profile=profile)
    if run.load_findings:
        return run

    registry = project.registry
    cache = ResultCache(project, use_cache)
    analysis = ProjectAnalysis(project)
    today = date.today()
    selected = products or project.topo_order
    for name in selected:
        if name not in project.products:
            raise ConfigError(f"Unknown product {name!r}. Known: {sorted(project.products)}")

    for name in [p for p in project.topo_order if p in selected]:
        product = project.products[name]
        product_analysis = analysis.of(name)
        statuses: dict[str, Status] = {}
        used_waivers: set[int] = set()
        halted_stage: str | None = None
        for planned in plan:
            config = planned.config
            if not _applies(config, product):
                continue
            if only_gates is not None and config.gate_id not in only_gates:
                continue
            blockers = [
                need
                for need in config.needs
                if statuses.get(need)
                in {Status.FAILED, Status.ERRORED, Status.BLOCKED, Status.PENDING}
            ]
            halted = halted_stage is not None and halted_stage != planned.stage.name
            if blockers or halted:
                why = f"needs {', '.join(blockers)}" if blockers else f"{halted_stage} failed"
                result = GateResult(
                    gate_id=config.gate_id,
                    uses=config.uses,
                    kind=planned.gate.kind,
                    product=name,
                    status=Status.BLOCKED,
                    stage=planned.stage.name,
                    findings=[
                        Finding(rule="GATE001", severity=Severity.INFO, message=f"Blocked: {why}")
                    ],
                )
            else:
                ctx = _context(project, product, product_analysis, analysis, planned, env_name)
                result, outcome = _run_gate(planned, ctx, cache)
                findings, used = apply_policy(outcome.findings, config, product, today)
                used_waivers |= used
                result.findings = findings
                result.status = status_from(outcome, findings)
                if config.allow_failure and result.status is Status.FAILED:
                    result.findings = [
                        f.model_copy(update={"severity": Severity.WARNING})
                        if f.severity is Severity.ERROR
                        else f
                        for f in findings
                    ]
                    result.status = Status.PASSED
            statuses[config.gate_id] = result.status
            run.results.append(result)
            registry.emit(PipelineEvent.GATE_FINISHED, result)
            if result.status in {Status.FAILED, Status.ERRORED} and (
                not planned.stage.continue_on_failure
            ):
                halted_stage = planned.stage.name
        run.results.extend(
            _waiver_result(
                product,
                used_waivers,
                today,
                audit_unused=profile == FULL_PROFILE and only_gates is None,
            )
        )
    registry.emit(PipelineEvent.PIPELINE_FINISHED, run)
    return run


def _waiver_result(
    product: Product, used: set[int], today: date, audit_unused: bool
) -> list[GateResult]:
    findings: list[Finding] = []
    file = f"{product.rel_dir}/waivers.yaml"
    for index, waiver in enumerate(product.waivers):
        if waiver.expires < today:
            findings.append(
                Finding(
                    rule="WAIVER001",
                    severity=Severity.ERROR,
                    message=f"Waiver for {waiver.rule} expired on {waiver.expires}",
                    file=file,
                    hint="Fix the underlying finding, or renew the waiver with its owner.",
                )
            )
        elif index not in used and audit_unused:
            findings.append(
                Finding(
                    rule="WAIVER002",
                    severity=Severity.WARNING,
                    message=f"Waiver for {waiver.rule} no longer matches any finding",
                    file=file,
                    hint="Delete it, so it can't hide a future finding.",
                )
            )
    if not findings:
        return []
    failed = any(f.severity is Severity.ERROR for f in findings)
    return [
        GateResult(
            gate_id="waivers",
            uses="waivers",
            kind=GateKind.DETERMINISTIC,
            product=product.name,
            status=Status.FAILED if failed else Status.PASSED,
            findings=findings,
            stage="policy",
        )
    ]


def as_json(run: PipelineRun) -> str:
    return json.dumps(
        {
            "exit_code": run.exit_code,
            "profile": run.profile,
            "load_findings": [f.model_dump(mode="json") for f in run.load_findings],
            "next_actions": run.next_actions,
            "results": [r.model_dump(mode="json") for r in run.results],
        },
        indent=2,
        sort_keys=True,
    )
