"""Factory side of the plugin views: builds the frozen public types from internal objects.

Plugins never import this module. It reads the core freely and imports the heavier parts lazily.
"""

from __future__ import annotations

import json
import weakref
from collections.abc import Callable, Iterator, Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from dpf.plugins import views
from dpf.plugins.views import (
    ArtifactContext,
    CatalogInfo,
    CheckInfo,
    ColumnInfo,
    CustomCheckInfo,
    EnvironmentInfo,
    GateContext,
    GrainProof,
    LintContext,
    ModelInfo,
    OutputInfo,
    PlanInfo,
    PlanModel,
    ProductInfo,
    ProjectInfo,
    RefInfo,
    RunSummary,
    SlaInfo,
    SourceColumnInfo,
    SourceInfo,
    StreamInfo,
    UseCaseInfo,
    WaiverInfo,
)

if TYPE_CHECKING:
    from dpf.models import SourceTable
    from dpf.pipeline import PipelineRun
    from dpf.plugins.api import CoreArtifactContext, CoreGateContext
    from dpf.project import Project
    from dpf.sql.analysis import ModelAnalysis, ProjectAnalysis


def _freeze[K, V](mapping: Mapping[K, V]) -> Mapping[K, V]:
    return MappingProxyType(dict(mapping))


def _memo[T](fn: Callable[[], T]) -> Callable[[], T]:
    cell: list[T] = []

    def get() -> T:
        if not cell:
            cell.append(fn())
        return cell[0]

    return get


class _LazyMap[V](Mapping[str, V]):
    """A read-only mapping whose values are built the first time they are asked for."""

    def __init__(self, keys: list[str], build: Callable[[str], V]) -> None:
        self._keys = keys
        self._build = build
        self._values: dict[str, V] = {}

    def __getitem__(self, key: str) -> V:
        if key not in self._keys:
            raise KeyError(key)
        if key not in self._values:
            self._values[key] = self._build(key)
        return self._values[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._keys)

    def __len__(self) -> int:
        return len(self._keys)


# --- Sources and environments ----------------------------------------------------------------


def _source_info(name: str, table: SourceTable) -> SourceInfo:
    stream = table.stream
    return SourceInfo(
        name=name,
        physical=table.physical,
        kind=table.kind,
        modeled=table.modeled,
        description=table.description,
        primary_key=tuple(table.primary_key),
        freshness_sla=table.freshness_sla,
        stream=StreamInfo(stream.event_time, stream.allowed_lateness) if stream else None,
        columns=tuple(
            SourceColumnInfo(c.name, c.type, c.nullable, c.description, tuple(c.tags))
            for c in table.columns
        ),
    )


# --- Models, plan, product ----------------------------------------------------------------------


def _model_info(
    name: str, analysis: ModelAnalysis, rendered: Callable[[str, str | None], str | None]
) -> ModelInfo:
    file = analysis.model
    return ModelInfo(
        name=file.name,
        path=file.path,
        sql=file.sql,
        refs=tuple(RefInfo(r.kind, r.namespace, r.name, r.line) for r in analysis.refs),
        columns=tuple(analysis.columns),
        types=_freeze(analysis.types),
        lineage=_freeze(
            {c: tuple(sorted(str(r) for r in refs)) for c, refs in analysis.lineage.items()}
        ),
        row_influence=tuple(sorted(str(r) for r in analysis.row_influence)),
        keys=tuple(sorted(tuple(sorted(k)) for k in analysis.keys)),
        _ast=analysis.ast,
        _rendered=lambda env: rendered(name, env),
    )


def _plan_info(project: Project, analysis: ProjectAnalysis, product: str, env: str) -> PlanInfo:
    from dpf.codegen import compile_product, render_core_files

    compiled = compile_product(project, analysis, product, env)
    naming = compiled.naming

    def names(kind: str, table: str) -> str:
        if kind == "source":
            found = project.source_table(table)
            if found is None:
                raise KeyError(f"Unknown source {table!r}")
            return naming.source(found.physical)
        return getattr(naming, kind)(product, table)

    return PlanInfo(
        product=product,
        env=env,
        models=tuple(PlanModel(m.name, m.path, m.published, m.select_sql) for m in compiled.models),
        setup_statements=tuple(compiled.setup_statements),
        build_statements=tuple(compiled.build_statements),
        publish_statements=tuple(compiled.publish_statements),
        checks=tuple(
            CheckInfo(c.id, c.output, c.kind, c.severity, c.description, c.sql)
            for c in compiled.checks
        ),
        core_files=_freeze(render_core_files(compiled)),
        _names=names,
    )


def _output_info(name: str, output: Any) -> OutputInfo:
    return OutputInfo(
        name=name,
        description=output.description,
        grain=tuple(output.grain),
        columns=tuple(
            ColumnInfo(
                name=c.name,
                type=c.type,
                nullable=c.nullable,
                classification=c.classification,
                description=c.description,
                accepted_values=(
                    tuple(c.checks.accepted_values)
                    if c.checks.accepted_values is not None
                    else None
                ),
                min=c.checks.range.min if c.checks.range else None,
                max=c.checks.range.max if c.checks.range else None,
                references=c.checks.references,
            )
            for c in output.columns
        ),
        min_rows=output.min_rows,
        checks=tuple(
            CustomCheckInfo(c.name, c.description, c.sql, c.severity) for c in output.checks
        ),
        partitioning=tuple(output.table.partitioning),
        sorted_by=tuple(output.table.sorted_by),
        format=output.table.format,
    )


def _product_info(
    project: Project,
    analysis: ProjectAnalysis,
    name: str,
    plan: Callable[[str, str | None], PlanInfo],
) -> ProductInfo:
    from dpf.pii import pii_report
    from dpf.sql.grain import proves_grain

    product = project.products[name]
    spec = product.spec
    product_analysis = analysis.of(name)

    def rendered(model: str, env: str | None) -> str | None:
        return next((m.rendered_sql for m in plan(name, env).models if m.name == model), None)

    def grain() -> tuple[GrainProof, ...]:
        proofs = []
        for output_name, output in sorted(product.contract.outputs.items()):
            model = product_analysis.models.get(output_name)
            keys = model.keys if model else set()
            proofs.append(
                GrainProof(
                    output_name,
                    tuple(output.grain),
                    proves_grain(keys, list(output.grain)),
                    tuple(sorted(tuple(sorted(k)) for k in keys)),
                )
            )
        return tuple(proofs)

    def pii() -> dict[str, Any]:
        return json.loads(json.dumps(pii_report(project, analysis, product), default=str))

    return ProductInfo(
        name=name,
        version=spec.version,
        owner=spec.owner,
        domain=spec.domain,
        description=spec.description,
        tags=tuple(spec.tags),
        use_cases=tuple(UseCaseInfo(u.name, u.consumer, u.description) for u in spec.use_cases),
        rel_dir=product.rel_dir,
        readme=product.readme,
        waivers=tuple(
            WaiverInfo(w.rule, w.reason, w.owner, w.expires, w.match) for w in product.waivers
        ),
        outputs=_freeze({n: _output_info(n, o) for n, o in product.contract.outputs.items()}),
        sla=SlaInfo(product.contract.sla.freshness, product.contract.sla.schedule),
        models=_freeze(
            {
                model: _model_info(model, product_analysis.models[model], rendered)
                for model in product_analysis.order
                if model in product_analysis.models
            }
        ),
        consumed_sources=tuple(spec.consumes.sources),
        consumed_products=_freeze({d.product: d.major for d in spec.consumes.products}),
        lineage=_freeze(
            {
                model: _freeze(
                    {c: tuple(sorted(str(r) for r in refs)) for c, refs in columns.items()}
                )
                for model, columns in product_analysis.lineage.items()
            }
        ),
        _grain=_memo(grain),
        _pii=pii,
        _plan=lambda env: plan(name, env),
    )


_PROJECTS: weakref.WeakKeyDictionary[Any, ProjectInfo] = weakref.WeakKeyDictionary()


def project_info(project: Project, analysis: ProjectAnalysis) -> ProjectInfo:
    """One ProjectInfo per ProjectAnalysis (that is, per run), built lazily."""
    cached = _PROJECTS.get(analysis)
    if cached is not None:
        return cached
    plans: dict[tuple[str, str], PlanInfo] = {}

    def plan(name: str, env: str | None) -> PlanInfo:
        key = (name, env or project.config.verify_environment)
        if key not in plans:
            plans[key] = _plan_info(project, analysis, *key)
        return plans[key]

    info = ProjectInfo(
        root=project.root,
        products=_LazyMap(
            list(project.topo_order), lambda n: _product_info(project, analysis, n, plan)
        ),
        topo_order=tuple(project.topo_order),
        environments=_freeze(
            {
                n: EnvironmentInfo(
                    n,
                    e.catalog,
                    e.schema_prefix,
                    _freeze(e.source_catalogs),
                    e.as_of,
                    e.require_release,
                )
                for n, e in project.config.environments.items()
            }
        ),
        catalogs=_freeze(
            {
                cname: CatalogInfo(
                    cname,
                    _freeze({t: _source_info(f"{cname}.{t}", tab) for t, tab in c.tables.items()}),
                )
                for cname, c in project.catalogs.items()
            }
        ),
        default_env=project.config.verify_environment,
        _upstream=lambda name: tuple(project.upstream(name)),
    )
    _PROJECTS[analysis] = info
    return info


# --- Contexts --------------------------------------------------------------------------------


def gate_context(ctx: CoreGateContext) -> GateContext:
    from dpf.codegen import compile_product, render_bundle

    info = project_info(ctx.project, ctx.project_analysis)

    def bundle() -> Mapping[str, str]:
        compiled = compile_product(ctx.project, ctx.project_analysis, ctx.product.name, ctx.env)
        return _freeze(render_bundle(ctx.project, ctx.project_analysis, compiled))

    return GateContext(
        project=info,
        product=info.product(ctx.product.name),
        env=ctx.env,
        config=ctx.config,
        gate_id=ctx.gate_id,
        _bundle=_memo(bundle),
    )


def lint_context(ctx: CoreGateContext, model: str) -> LintContext:
    info = project_info(ctx.project, ctx.project_analysis)
    product = info.product(ctx.product.name)
    return LintContext(project=info, product=product, env=ctx.env, model=product.models[model])


def artifact_context(ctx: CoreArtifactContext) -> ArtifactContext:
    info = project_info(ctx.project, ctx.project_analysis)
    return ArtifactContext(
        project=info,
        product=info.product(ctx.compiled.product.name),
        env=ctx.compiled.env,
        options=_freeze(ctx.options),
    )


def run_summary(run: PipelineRun) -> RunSummary:
    return views.RunSummary(
        profile=run.profile,
        exit_code=run.exit_code,
        results=tuple(r.model_copy(deep=True) for r in run.results),
        load_findings=tuple(f.model_copy(deep=True) for f in run.load_findings),
        next_actions=tuple(run.next_actions),
        warnings=tuple(run.warnings),
    )
