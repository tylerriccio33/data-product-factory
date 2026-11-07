"""The heart of the factory: compile a product into a deployable Trino SQL bundle.

The bundle is the deliverable. It is byte-identical for identical inputs, needs nothing from the
factory when it runs, and is laid out as write-audit-publish:

    01_setup.sql    schemas
    02_build.sql    contract-typed DDL and transforms, writing to a staging schema
    03_checks.sql   generated audits: every statement returns violating rows
    04_publish.sql  promote staging to the product schema, with comments
    manifest.json   hash of the inputs and of every generated file
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from dpf import __version__
from dpf.errors import FactoryError
from dpf.findings import Severity
from dpf.hashing import digest, hash_bytes
from dpf.models import ContractOutput, EnvironmentConfig
from dpf.plugins.api import CoreArtifactContext
from dpf.plugins.bridge import artifact_context
from dpf.plugins.registry import Registry
from dpf.project import Product, Project
from dpf.sql.analysis import DIALECT, ProjectAnalysis, Ref, parse_query, rewrite_tables

CHECK_MARKER = "-- @check "
STATEMENT_MARKER = "-- @statement\n"
MANIFEST = "manifest.json"
SQL_FILES = ("01_setup.sql", "02_build.sql", "03_checks.sql", "04_publish.sql")
AS_OF_FUNCTION = "dpf_as_of"


def quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def as_of_sql(as_of: str) -> str:
    if as_of == "now":
        return "CAST(current_timestamp AS TIMESTAMP(6))"
    return f"TIMESTAMP {literal(as_of.replace('T', ' '))}"


@dataclass(frozen=True)
class Naming:
    """Where an environment puts things."""

    env: EnvironmentConfig

    def _qualified(self, schema: str, name: str | None) -> str:
        parts = [self.env.catalog, f"{self.env.schema_prefix}{schema}"]
        return ".".join(quote(p) for p in ([*parts, name] if name else parts))

    def staging(self, product: str, name: str | None = None) -> str:
        return self._qualified(f"wap_{product}", name)

    def intermediate(self, product: str, name: str | None = None) -> str:
        return self._qualified(f"int_{product}", name)

    def published(self, product: str, name: str | None = None) -> str:
        return self._qualified(f"prd_{product}", name)

    def staging_parts(self, product: str, name: str) -> tuple[str, str, str]:
        return self.env.catalog, f"{self.env.schema_prefix}wap_{product}", name

    def intermediate_parts(self, product: str, name: str) -> tuple[str, str, str]:
        return self.env.catalog, f"{self.env.schema_prefix}int_{product}", name

    def published_parts(self, product: str, name: str) -> tuple[str, str, str]:
        return self.env.catalog, f"{self.env.schema_prefix}prd_{product}", name

    def source_parts(self, physical: str) -> tuple[str, str, str]:
        catalog, schema, table = physical.split(".")
        return self.env.source_catalogs.get(catalog, catalog), schema, table

    def source(self, physical: str) -> str:
        return ".".join(quote(p) for p in self.source_parts(physical))


@dataclass(frozen=True)
class CompiledCheck:
    id: str
    output: str
    kind: str
    severity: Severity
    description: str
    sql: str


@dataclass(frozen=True)
class CompiledModel:
    name: str
    path: str
    published: bool
    select_sql: str


@dataclass
class CompiledProduct:
    product: Product
    env: str
    naming: Naming
    input_hash: str
    setup_statements: list[str]
    models: list[CompiledModel]
    build_statements: list[str]
    checks: list[CompiledCheck]
    publish_statements: list[str]


def _run_artifact(registry: Registry, name: str, ctx: CoreArtifactContext) -> dict[str, str]:
    """Built-in generators get the factory's context; plugin generators the frozen public view."""
    generator = registry.artifact(name)  # raises the standard error for an unknown name
    builtin = registry.artifacts[name].plugin == "builtin"
    return generator(ctx if builtin else artifact_context(ctx))


def physical_mapper(project: Project, product: Product, naming: Naming):
    def mapper(ref: Ref) -> tuple[str | None, str, str] | None:
        if ref.kind == "source":
            table = project.source_table(ref.dependency)
            return naming.source_parts(table.physical) if table else None
        if ref.kind == "product":
            return naming.published_parts(ref.namespace, ref.name)
        if ref.kind == "model":
            if ref.name in product.contract.outputs:
                return naming.staging_parts(product.name, ref.name)
            if ref.name in product.models:
                return naming.intermediate_parts(product.name, ref.name)
        return None

    return mapper


def render_query(ast: exp.Expr, project: Project, product: Product, naming: Naming) -> str:
    """Logical names become physical ones, and the logical clock becomes this env's clock."""
    rewritten = rewrite_tables(ast, physical_mapper(project, product, naming))
    clock = sqlglot.parse_one(as_of_sql(naming.env.as_of), dialect=DIALECT)

    def substitute(node: exp.Expr) -> exp.Expr:
        if isinstance(node, exp.Anonymous) and str(node.this).lower() == AS_OF_FUNCTION:
            return clock.copy()
        return node

    return rewritten.transform(substitute).sql(dialect=DIALECT, pretty=True)


def _table_properties(output: ContractOutput) -> str:
    props = [f"format = {literal(output.table.format)}"]
    if output.table.partitioning:
        values = ", ".join(literal(p) for p in output.table.partitioning)
        props.append(f"partitioning = ARRAY[{values}]")
    if output.table.sorted_by:
        values = ", ".join(literal(p) for p in output.table.sorted_by)
        props.append(f"sorted_by = ARRAY[{values}]")
    return "WITH (\n  " + ",\n  ".join(props) + "\n)"


def _model_statements(product: Product, model: CompiledModel, naming: Naming) -> list[str]:
    if not model.published:
        target = naming.intermediate(product.name, model.name)
        return [f"CREATE OR REPLACE VIEW {target} AS\n{model.select_sql}"]
    output = product.contract.outputs[model.name]
    target = naming.staging(product.name, model.name)
    definitions = ",\n".join(f"  {quote(c.name)} {c.type}" for c in output.columns)
    names = ", ".join(quote(c.name) for c in output.columns)
    return [
        f"CREATE OR REPLACE TABLE {target} (\n{definitions}\n)\n{_table_properties(output)}",
        f"INSERT INTO {target} ({names})\n"
        f"SELECT {names} FROM (\n{model.select_sql}\n) AS dpf_model",
    ]


def _reference_target(
    reference: str, project: Project, product: Product, naming: Naming
) -> tuple[str, str] | None:
    """Resolve source.c.t.col, product.p.o.col, or output.col into (relation, column)."""
    parts = reference.split(".")
    if len(parts) == 4 and parts[0] == "source":
        table = project.source_table(f"{parts[1]}.{parts[2]}")
        return (naming.source(table.physical), parts[3]) if table else None
    if len(parts) == 4 and parts[0] == "product":
        return naming.published(parts[1], parts[2]), parts[3]
    if len(parts) == 2 and parts[0] in product.contract.outputs:
        return naming.staging(product.name, parts[0]), parts[1]
    return None


def _output_checks(
    project: Project, product: Product, name: str, output: ContractOutput, naming: Naming
) -> list[CompiledCheck]:
    """Everything the contract promises about an output becomes an executable audit."""
    table = naming.staging(product.name, name)
    checks: list[CompiledCheck] = []

    def add(check: str, kind: str, description: str, sql: str, severity=Severity.ERROR) -> None:
        checks.append(CompiledCheck(f"{name}.{check}", name, kind, severity, description, sql))

    add(
        "min_rows",
        "row_count",
        f"{name} has at least {output.min_rows} row(s)",
        f"SELECT 1 AS violation WHERE (SELECT count(*) FROM {table}) < {output.min_rows}",
    )
    grain = ", ".join(quote(c) for c in output.grain)
    add(
        "grain",
        "unique_grain",
        f"{name} is unique on ({', '.join(output.grain)})",
        f"SELECT {grain} FROM {table} GROUP BY {grain} HAVING count(*) > 1",
    )
    for column in output.columns:
        col = quote(column.name)
        if not column.nullable:
            add(
                f"{column.name}.not_null",
                "not_null",
                f"{column.name} is never NULL",
                f"SELECT {col} FROM {table} WHERE {col} IS NULL",
            )
        rules = column.checks
        if rules.accepted_values is not None:
            values = ", ".join(literal(v) for v in rules.accepted_values)
            add(
                f"{column.name}.accepted_values",
                "accepted_values",
                f"{column.name} is one of the accepted values",
                f"SELECT {col} FROM {table} WHERE CAST({col} AS VARCHAR) NOT IN ({values})",
            )
        if rules.range is not None:
            bounds = []
            if rules.range.min is not None:
                bounds.append(f"{col} < {rules.range.min}")
            if rules.range.max is not None:
                bounds.append(f"{col} > {rules.range.max}")
            if bounds:
                add(
                    f"{column.name}.range",
                    "range",
                    f"{column.name} is within its contracted range",
                    f"SELECT {col} FROM {table} WHERE {' OR '.join(bounds)}",
                )
        if rules.references is not None:
            target = _reference_target(rules.references, project, product, naming)
            if target:
                relation, foreign = target
                add(
                    f"{column.name}.references",
                    "references",
                    f"{column.name} references {rules.references}",
                    f"SELECT {col} FROM {table} WHERE {col} IS NOT NULL AND {col} NOT IN "
                    f"(SELECT {quote(foreign)} FROM {relation})",
                )
    for custom in output.checks:
        try:
            ast = parse_query(custom.sql)
        except ParseError as exc:
            raise FactoryError(f"Custom check {custom.name!r} does not parse: {exc}") from exc
        add(
            custom.name,
            "custom",
            custom.description,
            render_query(ast, project, product, naming),
            custom.severity,
        )
    return checks


def _freshness_checks(project: Project, product: Product, naming: Naming) -> list[CompiledCheck]:
    """The freshness SLA becomes SQL: stream event time must be recent against the clock."""
    checks: list[CompiledCheck] = []
    budget = int(product.contract.sla.freshness.total_seconds())
    for ref in sorted(product.spec.consumes.sources):
        table = project.source_table(ref)
        if table is None or table.stream is None:
            continue
        relation = naming.source(table.physical)
        event_time = quote(table.stream.event_time)
        lateness = int(table.stream.allowed_lateness.total_seconds())
        checks.append(
            CompiledCheck(
                f"sla.freshness.{ref}",
                "*",
                "freshness",
                Severity.ERROR,
                f"{ref} is within the {budget}s freshness SLA, after allowed lateness",
                f"SELECT 1 AS violation WHERE (SELECT max({event_time}) FROM {relation}) "
                f"- INTERVAL '{lateness}' SECOND < {as_of_sql(naming.env.as_of)} "
                f"- INTERVAL '{budget}' SECOND",
            )
        )
    return checks


def compile_product(
    project: Project, analysis: ProjectAnalysis, name: str, env: str
) -> CompiledProduct:
    product = project.products[name]
    product_analysis = analysis.of(name)
    environment = project.config.environments.get(env)
    if environment is None:
        raise FactoryError(f"Unknown environment {env!r}")
    naming = Naming(environment)

    setup = [
        f"CREATE SCHEMA IF NOT EXISTS {schema}"
        for schema in (
            naming.staging(name),
            naming.intermediate(name),
            naming.published(name),
        )
    ]

    models: list[CompiledModel] = []
    build: list[str] = []
    for model_name in product_analysis.order:
        ast = product_analysis.models[model_name].ast
        if ast is None:
            continue
        model = CompiledModel(
            model_name,
            product.models[model_name].path,
            model_name in product.contract.outputs,
            render_query(ast, project, product, naming),
        )
        models.append(model)
        build.extend(_model_statements(product, model, naming))

    checks = [
        check
        for output_name, output in sorted(product.contract.outputs.items())
        for check in _output_checks(project, product, output_name, output, naming)
    ]
    checks.extend(_freshness_checks(project, product, naming))

    publish: list[str] = []
    for output_name, output in sorted(product.contract.outputs.items()):
        target = naming.published(name, output_name)
        staging = naming.staging(name, output_name)
        publish.append(
            f"CREATE OR REPLACE TABLE {target}\n{_table_properties(output)} AS\n"
            f"SELECT * FROM {staging}"
        )
        if output.description:
            publish.append(f"COMMENT ON TABLE {target} IS {literal(output.description)}")
        publish.extend(
            f"COMMENT ON COLUMN {target}.{quote(c.name)} IS {literal(c.description)}"
            for c in output.columns
            if c.description
        )
        publish.append(f"DROP TABLE {staging}")

    return CompiledProduct(
        product=product,
        env=env,
        naming=naming,
        input_hash=digest(
            {
                "closure": project.closure_hash(name),
                "environment": environment.model_dump(mode="json"),
                "generator": __version__,
            }
        ),
        setup_statements=setup,
        models=models,
        build_statements=build,
        checks=checks,
        publish_statements=publish,
    )


def _script(statements: list[str], banner: str) -> str:
    return banner + "".join(f"{STATEMENT_MARKER}{statement};\n\n" for statement in statements)


def split_script(script: str) -> list[str]:
    """Recover a generated script's statements, for anything that needs them one at a time."""
    parts = script.split(STATEMENT_MARKER)[1:]
    return [part.strip().rstrip(";") for part in parts]


def _render_checks(compiled: CompiledProduct, banner: str) -> str:
    parts = [banner]
    for check in compiled.checks:
        meta = {
            "id": check.id,
            "output": check.output,
            "kind": check.kind,
            "severity": check.severity.value,
            "description": check.description,
        }
        parts.append(f"{CHECK_MARKER}{json.dumps(meta, sort_keys=True)}\n{check.sql};\n\n")
    return "".join(parts)


def parse_checks(script: str) -> list[tuple[dict[str, str], str]]:
    """Split 03_checks.sql back into (metadata, sql), so any runner can drive the audits."""
    checks: list[tuple[dict[str, str], str]] = []
    for block in script.split(CHECK_MARKER)[1:]:
        header, _, body = block.partition("\n")
        checks.append((json.loads(header), body.strip().rstrip(";")))
    return checks


def render_core_files(compiled: CompiledProduct) -> dict[str, str]:
    """The four SQL files of a bundle, before any artifact is added."""
    product = compiled.product
    banner = (
        f"-- GENERATED by dpf {__version__}. Do not edit: change the product and recompile.\n"
        f"-- product={product.name} version={product.spec.version} env={compiled.env}\n"
        f"-- input_hash={compiled.input_hash}\n\n"
    )
    return {
        "01_setup.sql": _script(compiled.setup_statements, banner),
        "02_build.sql": _script(compiled.build_statements, banner),
        "03_checks.sql": _render_checks(compiled, banner),
        "04_publish.sql": _script(compiled.publish_statements, banner),
    }


def render_bundle(
    project: Project, analysis: ProjectAnalysis, compiled: CompiledProduct
) -> dict[str, str]:
    """Every file in the bundle as {relative path: content}, including the manifest."""
    product = compiled.product
    files = render_core_files(compiled)
    registry = project.registry
    for artifact in project.config.artifacts:
        generated = _run_artifact(
            registry, artifact, CoreArtifactContext(project, analysis, compiled)
        )
        for path, content in generated.items():
            if path in files or path == MANIFEST:
                raise FactoryError(f"Artifact {artifact!r} tried to overwrite {path}")
            files[path] = content
    manifest = {
        "product": product.name,
        "version": product.spec.version,
        "env": compiled.env,
        "generator": __version__,
        "input_hash": compiled.input_hash,
        "files": {path: hash_bytes(content.encode()) for path, content in sorted(files.items())},
    }
    files[MANIFEST] = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    return files


def write_bundle(directory: Path, files: dict[str, str]) -> None:
    for path, content in files.items():
        target = directory / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)


def bundle_dir(project: Project, env: str, product: str) -> Path:
    return project.target_dir(env) / product


def verify_bundle(directory: Path) -> list[str]:
    """Problems with a bundle on disk: missing files, or edits since it was generated."""
    manifest_path = directory / MANIFEST
    if not manifest_path.is_file():
        return [f"{manifest_path} does not exist; run `dpf sync`"]
    manifest = json.loads(manifest_path.read_text())
    problems = []
    for path, expected in manifest["files"].items():
        target = directory / path
        if not target.is_file():
            problems.append(f"{path} is missing")
        elif hash_bytes(target.read_bytes()) != expected:
            problems.append(f"{path} was modified after generation")
    return problems


def bundle_problems(project: Project, analysis: ProjectAnalysis, name: str, env: str) -> list[str]:
    """Why the bundle on disk is not what `dpf sync` would write now. Empty means up to date."""
    files = render_bundle(project, analysis, compile_product(project, analysis, name, env))
    directory = bundle_dir(project, env, name)
    if not directory.is_dir():
        return [f"{directory} does not exist"]
    return [
        *verify_bundle(directory),
        *(
            f"{path} is stale, run `dpf sync`"
            for path, content in files.items()
            if (directory / path).is_file() and (directory / path).read_text() != content
        ),
    ]
