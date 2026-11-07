"""Frozen, read-only views of the factory's state: everything a plugin may rely on.

The factory builds these from its internal objects at the plugin boundary. Plugins never receive
`Project`, `Product`, analyses or compiled bundles, so those can change freely. This module does
not import the factory core (it reads the internal objects by attribute), and the factory-side
construction lives in the `from_*` functions at the bottom.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from sqlglot import exp

from dpf.findings import Finding, GateResult, Severity

if TYPE_CHECKING:
    from dpf.codegen import CompiledProduct
    from dpf.pipeline import PipelineRun
    from dpf.plugins.api import ArtifactContext as InternalArtifactContext
    from dpf.plugins.api import GateContext as InternalGateContext
    from dpf.plugins.api import LintContext as InternalLintContext


def _freeze[K, V](mapping: Mapping[K, V]) -> Mapping[K, V]:
    return MappingProxyType(dict(mapping))


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    type: str
    nullable: bool
    classification: str  # public | internal | confidential | pii | restricted
    description: str


@dataclass(frozen=True)
class OutputInfo:
    name: str
    description: str
    grain: tuple[str, ...]
    columns: tuple[ColumnInfo, ...]


@dataclass(frozen=True)
class SourceColumnInfo:
    name: str
    type: str
    nullable: bool
    description: str
    tags: tuple[str, ...]


@dataclass(frozen=True)
class SourceInfo:
    name: str  # catalog.table, as written in `consumes.sources`
    physical: str
    kind: str  # batch | stream
    description: str
    primary_key: tuple[str, ...]
    columns: tuple[SourceColumnInfo, ...]


@dataclass(frozen=True)
class ModelInfo:
    name: str
    path: str  # relative to the project root
    sql: str
    # A private copy of the parsed statement, or None when it does not parse. Mutating it is
    # harmless but never reaches the factory.
    ast: exp.Query | None


@dataclass(frozen=True)
class ProductInfo:
    name: str
    version: str
    owner: str
    domain: str
    description: str
    tags: tuple[str, ...]
    rel_dir: str  # the product directory, relative to the project root
    outputs: Mapping[str, OutputInfo]
    models: Mapping[str, ModelInfo]
    sources: Mapping[str, SourceInfo]  # consumed sources, by `catalog.table`
    upstream_products: tuple[str, ...]
    freshness: timedelta  # the SLA
    schedule: timedelta
    # model -> column -> the terminal source or product columns it derives from ("table.column")
    lineage: Mapping[str, Mapping[str, tuple[str, ...]]]


@dataclass(frozen=True)
class CheckInfo:
    id: str
    output: str
    severity: Severity
    description: str
    sql: str


@dataclass(frozen=True)
class CompiledInfo:
    env: str
    setup_statements: tuple[str, ...]
    build_statements: tuple[str, ...]
    publish_statements: tuple[str, ...]
    checks: tuple[CheckInfo, ...]
    _published: Callable[[str], str] = field(repr=False)

    def published_name(self, table: str) -> str:
        """The fully qualified, quoted name of a table in this product's published schema, in
        this environment. Use it for outputs and for tables an artifact adds beside them."""
        return self._published(table)


def _finding(
    rule: str,
    message: str,
    severity: Severity = Severity.ERROR,
    file: str | None = None,
    line: int | None = None,
    hint: str | None = None,
) -> Finding:
    return Finding(rule=rule, severity=severity, message=message, file=file, line=line, hint=hint)


@dataclass(frozen=True)
class GateContext:
    root: Path  # the project root, for reading files a gate depends on
    product: ProductInfo
    config: Any  # the gate's validated `Config`
    gate_id: str
    env: str
    _compile: Callable[[], CompiledInfo] = field(repr=False)

    def compiled(self) -> CompiledInfo:
        return self._compile()

    def finding(
        self,
        rule: str,
        message: str,
        severity: Severity = Severity.ERROR,
        file: str | None = None,
        line: int | None = None,
        hint: str | None = None,
    ) -> Finding:
        return _finding(rule, message, severity, file, line, hint)


@dataclass(frozen=True)
class LintContext:
    product: ProductInfo
    model: ModelInfo


@dataclass(frozen=True)
class ArtifactContext:
    root: Path
    product: ProductInfo
    compiled: CompiledInfo
    options: Mapping[str, Any]


@dataclass(frozen=True)
class RunSummary:
    """What a hook or reporter sees of a finished run."""

    profile: str
    exit_code: int
    results: tuple[GateResult, ...]
    load_findings: tuple[Finding, ...]
    next_actions: tuple[str, ...]
    # Problems with the run itself, such as a hook that raised (HOOK001). They never change
    # `exit_code`.
    warnings: tuple[Finding, ...]

    def for_product(self, product: str) -> list[GateResult]:
        return [r for r in self.results if r.product == product]


# --- Factory side: build the views from internal objects ---------------------------------------


def product_info(project: Any, analysis: Any) -> ProductInfo:
    """`analysis` is the product's ProductAnalysis."""
    product = analysis.product
    spec = product.spec
    sources = {}
    for name in spec.consumes.sources:
        table = project.source_table(name)
        if table is not None:
            sources[name] = SourceInfo(
                name=name,
                physical=table.physical,
                kind=table.kind,
                description=table.description,
                primary_key=tuple(table.primary_key),
                columns=tuple(
                    SourceColumnInfo(c.name, c.type, c.nullable, c.description, tuple(c.tags))
                    for c in table.columns
                ),
            )
    return ProductInfo(
        name=product.name,
        version=spec.version,
        owner=spec.owner,
        domain=spec.domain,
        description=spec.description,
        tags=tuple(spec.tags),
        rel_dir=product.rel_dir,
        outputs=_freeze(
            {
                name: OutputInfo(
                    name=name,
                    description=output.description,
                    grain=tuple(output.grain),
                    columns=tuple(
                        ColumnInfo(c.name, c.type, c.nullable, c.classification, c.description)
                        for c in output.columns
                    ),
                )
                for name, output in product.contract.outputs.items()
            }
        ),
        models=_freeze({name: model_info(a) for name, a in analysis.models.items()}),
        sources=_freeze(sources),
        upstream_products=tuple(d.product for d in spec.consumes.products),
        freshness=product.contract.sla.freshness,
        schedule=product.contract.sla.schedule,
        lineage=_freeze(
            {
                model: _freeze(
                    {col: tuple(sorted(str(r) for r in refs)) for col, refs in columns.items()}
                )
                for model, columns in analysis.lineage.items()
            }
        ),
    )


def model_info(model_analysis: Any) -> ModelInfo:
    file = model_analysis.model
    ast = model_analysis.ast
    return ModelInfo(file.name, file.path, file.sql, ast.copy() if ast is not None else None)


def compiled_info(compiled: CompiledProduct) -> CompiledInfo:
    name = compiled.product.name
    return CompiledInfo(
        env=compiled.env,
        setup_statements=tuple(compiled.setup_statements),
        build_statements=tuple(compiled.build_statements),
        publish_statements=tuple(compiled.publish_statements),
        checks=tuple(
            CheckInfo(c.id, c.output, c.severity, c.description, c.sql) for c in compiled.checks
        ),
        _published=lambda table: compiled.naming.published(name, table),
    )


def gate_context(ctx: InternalGateContext) -> GateContext:
    return GateContext(
        root=ctx.project.root,
        product=product_info(ctx.project, ctx.analysis),
        config=ctx.config,
        gate_id=ctx.gate_id,
        env=ctx.env,
        _compile=lambda: compiled_info(ctx.compiled()),
    )


def lint_context(ctx: InternalLintContext) -> LintContext:
    return LintContext(product_info(ctx.project, ctx.analysis), model_info(ctx.model))


def artifact_context(ctx: InternalArtifactContext) -> ArtifactContext:
    name = ctx.compiled.product.name
    return ArtifactContext(
        root=ctx.project.root,
        product=product_info(ctx.project, ctx.project_analysis.of(name)),
        compiled=compiled_info(ctx.compiled),
        options=_freeze(ctx.options),
    )


def run_summary(run: PipelineRun) -> RunSummary:
    return RunSummary(
        profile=run.profile,
        exit_code=run.exit_code,
        results=tuple(r.model_copy(deep=True) for r in run.results),
        load_findings=tuple(f.model_copy(deep=True) for f in run.load_findings),
        next_actions=tuple(run.next_actions),
        warnings=tuple(run.warnings),
    )
