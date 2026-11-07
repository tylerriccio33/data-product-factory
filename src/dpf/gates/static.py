"""Gates that need no data: they reason about SQL, contracts, docs, and generated code."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import timedelta

import sqlglot
from pydantic import BaseModel, ConfigDict, Field
from sqlglot import exp
from sqlglot.errors import ParseError
from sqlglot.optimizer.qualify import qualify

from dpf.codegen import (
    SQL_FILES,
    compile_product,
    parse_checks,
    render_bundle,
    split_script,
)
from dpf.contract_sync import UNKNOWN_TYPE
from dpf.contracts import Bump, actual_bump, diff_contracts
from dpf.findings import Finding, GateOutcome, Severity
from dpf.models import parse_semver
from dpf.plugins.api import Gate, GateContext, InputScope
from dpf.sql.analysis import (
    DIALECT,
    PLACEHOLDER_TYPE,
    cte_names,
    internal_form,
    parse_query,
    schema_for,
)
from dpf.sql.grain import proves_grain
from dpf.sql.types import canonical_type


class LintGate(Gate):
    id = "sql.lint"
    summary = "Parse every model, then run all registered SQL lint rules"

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        from dpf.plugins.api import LintContext

        yield from ctx.analysis.findings
        for model in ctx.analysis.models.values():
            if model.ast is None:
                continue
            lint = LintContext(ctx.project, ctx.product, ctx.analysis, model)
            for rule in ctx.project.registry.lint_rules.values():
                yield from rule.value(lint)

        used = {r.dependency for m in ctx.analysis.models.values() for r in m.refs}
        spec = ctx.product.spec.consumes
        declared = [*spec.sources, *(d.product for d in spec.products)]
        for dependency in declared:
            if dependency not in used:
                yield ctx.finding(
                    "SQL007",
                    f"{dependency} is declared in consumes but never used",
                    Severity.WARNING,
                    file=f"{ctx.product.rel_dir}/product.yaml",
                    hint="Remove it, so that lineage and impact analysis stay accurate.",
                )


class CodegenVerifyGate(Gate):
    id = "codegen.verify"
    summary = "The bundle is reproducible, valid Trino, stays in its footprint, and is complete"

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        name = ctx.product.name

        def render() -> dict[str, str]:
            compiled = compile_product(ctx.project, ctx.project_analysis, name, ctx.env)
            return render_bundle(ctx.project, ctx.project_analysis, compiled)

        first, second = render(), render()
        for path in sorted(set(first) | set(second)):
            if first.get(path) != second.get(path):
                yield ctx.finding(
                    "CG001",
                    f"Generated file {path} differs between identical compilations",
                    hint="An artifact generator is using a clock, randomness, or unordered data.",
                )

        compiled = compile_product(ctx.project, ctx.project_analysis, name, ctx.env)
        allowed = self._footprint(ctx, compiled)
        statements = [
            (path, statement)
            for path in (SQL_FILES[0], SQL_FILES[1], SQL_FILES[3])
            for statement in split_script(first[path])
        ]
        statements.extend((SQL_FILES[2], sql) for _, sql in parse_checks(first[SQL_FILES[2]]))
        for path, statement in statements:
            label = f"<generated>/{path}"
            try:
                ast = sqlglot.parse_one(statement, dialect=DIALECT)
            except ParseError as exc:
                yield ctx.finding(
                    "CG002",
                    f"Generated statement doesn't parse: {str(exc).splitlines()[0]}",
                    file=label,
                )
                continue
            cte = cte_names(ast)
            for table in ast.find_all(exp.Table):
                parts = (table.catalog, table.db, table.name)
                if not table.catalog and table.name in cte:
                    continue
                if parts not in allowed and (table.catalog, table.db) not in allowed:
                    yield ctx.finding(
                        "CG003",
                        f"{'.'.join(p for p in parts if p)} is outside this product's footprint",
                        file=label,
                        hint="A custom check or model is reading something undeclared.",
                    )

        check_ids = {c.id for c in compiled.checks}
        for output_name, output in sorted(ctx.product.contract.outputs.items()):
            required = [f"{output_name}.grain", f"{output_name}.min_rows"]
            required += [
                f"{output_name}.{c.name}.not_null" for c in output.columns if not c.nullable
            ]
            for check in required:
                if check not in check_ids:
                    yield ctx.finding("CG004", f"No generated check for guarantee {check}")
            known = {c.name for c in output.columns}
            layout = [*output.table.partitioning, *output.table.sorted_by]
            for expression in layout:
                names = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", expression)
                # Transforms read like month(col) or bucket(col, 16); sort keys may add a direction.
                columns = [
                    n
                    for n in names
                    if n.lower()
                    not in {"year", "month", "day", "hour", "bucket", "truncate", "asc", "desc"}
                ]
                for column in columns:
                    if column not in known:
                        yield ctx.finding(
                            "CG005",
                            f"{output_name}: table layout {expression!r} names unknown column "
                            f"{column!r}",
                            file=f"{ctx.product.rel_dir}/contract.yaml",
                        )

    def _footprint(self, ctx: GateContext, compiled) -> set[tuple[str, ...]]:
        naming = compiled.naming
        name = ctx.product.name
        allowed: set[tuple[str, ...]] = set()
        for ref in ctx.product.spec.consumes.sources:
            table = ctx.project.source_table(ref)
            if table:
                allowed.add(naming.source_parts(table.physical))
        for dependency in ctx.product.spec.consumes.products:
            upstream = ctx.project.products.get(dependency.product)
            for output in upstream.contract.outputs if upstream else {}:
                allowed.add(naming.published_parts(dependency.product, output))
        for maker in (naming.staging_parts, naming.intermediate_parts, naming.published_parts):
            allowed.add(maker(name, "")[:2])
        return allowed


class ContractSchemaGate(Gate):
    id = "contract.schema"
    summary = "Each model statically produces exactly the contracted columns and provable types"

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        contract_file = f"{ctx.product.rel_dir}/contract.yaml"
        outputs = ctx.product.contract.outputs
        if not outputs:
            yield ctx.finding(
                "CONTRACT001",
                "The contract declares no outputs",
                file=contract_file,
                hint="Run `dpf contract sync <product> --output <model> --write`.",
            )
            return
        for name in sorted(set(outputs) - set(ctx.product.models)):
            yield ctx.finding(
                "CONTRACT001",
                f"Output {name} has no model file",
                file=contract_file,
                hint=f"Create {ctx.product.rel_dir}/models/{name}.sql.",
            )
        sync = f"Run `dpf contract sync {ctx.product.name} --write`, then review the diff."
        for name, output in sorted(outputs.items()):
            model = ctx.analysis.models.get(name)
            if model is None or model.qualified is None:
                continue
            expected = {c.name: c for c in output.columns}
            actual = set(model.columns)
            for column in sorted(actual - set(expected)):
                yield ctx.finding(
                    "CONTRACT002",
                    f"{name}.{column} is produced by the model but not in the contract",
                    file=contract_file,
                    hint=sync,
                )
            for column in sorted(set(expected) - actual):
                yield ctx.finding(
                    "CONTRACT002",
                    f"{name}.{column} is in the contract but not produced by the model",
                    file=contract_file,
                    hint=sync,
                )
            for column in sorted(set(expected) & actual):
                inferred = model.types.get(column)
                wanted = canonical_type(expected[column].type)
                if inferred is None:
                    yield ctx.finding(
                        "CONTRACT004",
                        f"{name}.{column}: its type can't be proven statically",
                        file=model.model.path,
                        hint=(
                            "Wrap the expression in CAST(... AS <the real type>) and declare that "
                            "type in the contract."
                            if wanted == UNKNOWN_TYPE
                            else f"Wrap the expression in CAST(... AS {wanted})."
                        ),
                    )
                elif inferred != wanted:
                    yield ctx.finding(
                        "CONTRACT003",
                        f"{name}.{column}: the contract says {wanted}, the model produces "
                        f"{inferred}",
                        file=contract_file,
                        hint="Add an explicit CAST in the model, or change the contract.",
                    )
            for column in output.grain:
                if column not in expected:
                    yield ctx.finding(
                        "CONTRACT005",
                        f"{name}: grain column {column} is not in the contract",
                        file=contract_file,
                    )
                elif expected[column].nullable:
                    yield ctx.finding(
                        "CONTRACT005",
                        f"{name}: grain column {column} must be nullable: false",
                        file=contract_file,
                    )
        yield from self._outer_join_nulls(ctx)
        yield from self._custom_checks(ctx)

    def _outer_join_nulls(self, ctx: GateContext) -> Iterator[Finding]:
        for name, output in sorted(ctx.product.contract.outputs.items()):
            analysis = ctx.analysis.models.get(name)
            query = analysis.qualified if analysis else None
            if not isinstance(query, exp.Select):
                continue
            outer = {
                join.alias_or_name
                for join in query.args.get("joins") or []
                if (join.side or "").upper() in {"LEFT", "FULL"}
            }
            for projection in query.selects:
                inner = projection.unalias()
                if isinstance(inner, exp.Cast):
                    inner = inner.this
                column = output.column(projection.alias_or_name)
                if (
                    isinstance(inner, exp.Column)
                    and inner.table in outer
                    and column is not None
                    and not column.nullable
                ):
                    yield ctx.finding(
                        "CONTRACT006",
                        f"{name}.{column.name} is nullable: false but comes from the outer "
                        f"side of a join ({inner.table})",
                        file=ctx.product.models[name].path,
                        hint="Wrap it in COALESCE, or declare it nullable.",
                    )

    def _custom_checks(self, ctx: GateContext) -> Iterator[Finding]:
        schema = schema_for(ctx.project, ctx.product)
        schema["model"][ctx.product.name] = {
            name: dict.fromkeys(model.columns, PLACEHOLDER_TYPE)
            for name, model in ctx.analysis.models.items()
        }
        names = set(ctx.product.models)
        for name, output in sorted(ctx.product.contract.outputs.items()):
            for check in output.checks:
                try:
                    ast = internal_form(parse_query(check.sql), ctx.product.name, names)
                    qualify(ast, schema=schema, dialect=DIALECT, quote_identifiers=False)
                except Exception as exc:  # the check will never run, so it guarantees nothing
                    yield ctx.finding(
                        "CONTRACT007",
                        f"{name}: custom check {check.name!r} is invalid: "
                        f"{str(exc).splitlines()[0]}",
                        file=f"{ctx.product.rel_dir}/contract.yaml",
                    )


class LineagePolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Source columns with these tags may never reach any product output.
    forbidden_tags: list[str] = Field(default_factory=lambda: ["restricted"])


class LineagePolicyGate(Gate):
    id = "lineage.policy"
    summary = "Column-level lineage proves sensitive data is classified, or never published"
    Config = LineagePolicyConfig

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        forbidden = set(ctx.config.forbidden_tags)
        contract_file = f"{ctx.product.rel_dir}/contract.yaml"
        for name, output in sorted(ctx.product.contract.outputs.items()):
            lineage = ctx.analysis.lineage.get(name, {})
            for column in output.columns:
                label = f"{name}.{column.name}"
                for ref in sorted(lineage.get(column.name, set())):
                    parts = ref.table.split(".")
                    if parts[0] == "source" and len(parts) == 3:
                        table = ctx.project.source_table(f"{parts[1]}.{parts[2]}")
                        source_column = table.column(ref.column) if table else None
                        tags = set(source_column.tags) if source_column else set()
                        for tag in sorted(tags & forbidden):
                            yield ctx.finding(
                                "LINEAGE002",
                                f"{label} is derived from {ref}, tagged {tag!r}, which may not "
                                "reach any data product",
                                file=contract_file,
                                hint="Remove the column. If there's a real need, take it to "
                                "the data's owner.",
                            )
                        if "pii" in tags and column.classification != "pii":
                            yield ctx.finding(
                                "LINEAGE001",
                                f"{label} is derived from pii column {ref} but classified "
                                f"{column.classification!r}",
                                file=contract_file,
                                hint="Set classification: pii, or stop selecting the column.",
                            )
                    elif parts[0] == "product" and len(parts) == 3:
                        upstream = ctx.project.products.get(parts[1])
                        spec = upstream.contract.outputs.get(parts[2]) if upstream else None
                        source_column = spec.column(ref.column) if spec else None
                        if (
                            source_column
                            and source_column.classification == "pii"
                            and column.classification != "pii"
                        ):
                            yield ctx.finding(
                                "LINEAGE003",
                                f"{label} is derived from pii column {ref} but classified "
                                f"{column.classification!r}",
                                file=contract_file,
                                hint="Set classification: pii, or stop selecting the column.",
                            )


class GrainProofGate(Gate):
    id = "grain.proof"
    summary = "Statically prove each output's grain from GROUP BYs, keys, and to-one joins"

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        for name, output in sorted(ctx.product.contract.outputs.items()):
            model = ctx.analysis.models.get(name)
            if model is None or model.qualified is None:
                continue
            if not proves_grain(model.keys, output.grain):
                found = sorted(sorted(key) for key in model.keys)
                yield ctx.finding(
                    "GRAIN001",
                    f"Cannot prove {name} is unique on {output.grain}. Provable keys: "
                    f"{found or 'none'}",
                    file=model.model.path,
                    hint="Aggregate before joining so that each join is to-one on a known key. "
                    "See `dpf explain GRAIN001`.",
                )


class SlaBudgetGate(Gate):
    id = "sla.budget"
    summary = "The promised freshness is achievable given input SLAs and the build schedule"

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        contract_file = f"{ctx.product.rel_dir}/contract.yaml"
        sla = ctx.product.contract.sla
        if sla.freshness < sla.schedule:
            yield ctx.finding(
                "SLA001",
                f"Freshness {sla.freshness} is shorter than the build schedule {sla.schedule}",
                file=contract_file,
            )
        for ref in ctx.product.spec.consumes.sources:
            table = ctx.project.source_table(ref)
            if table is None:
                continue
            if table.freshness_sla is None:
                yield ctx.finding(
                    "SLA003",
                    f"Source {ref} declares no freshness_sla, so the budget can't be proven",
                    Severity.WARNING,
                    file=contract_file,
                )
                continue
            lateness = table.stream.allowed_lateness if table.stream else timedelta(0)
            need = table.freshness_sla + lateness + sla.schedule
            if need > sla.freshness:
                yield ctx.finding(
                    "SLA002",
                    f"Freshness {sla.freshness} is impossible: {ref} may be "
                    f"{table.freshness_sla} stale with {lateness} lateness, plus a "
                    f"{sla.schedule} schedule, totalling {need}",
                    file=contract_file,
                    hint="Relax the SLA (a major bump if released), or build more often.",
                )
        for dependency in ctx.product.spec.consumes.products:
            upstream = ctx.project.products.get(dependency.product)
            if upstream is None:
                continue
            need = upstream.contract.sla.freshness + sla.schedule
            if need > sla.freshness:
                yield ctx.finding(
                    "SLA002",
                    f"Freshness {sla.freshness} is impossible: {upstream.name} guarantees only "
                    f"{upstream.contract.sla.freshness}, plus a {sla.schedule} schedule, "
                    f"totalling {need}",
                    file=contract_file,
                )


class DocsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    required_sections: list[str] = Field(
        default_factory=lambda: ["Purpose", "Grain", "Usage", "Limitations"]
    )
    min_description_length: int = 15
    # A data product serves several purposes. One consumer suggests a mart, not a product.
    min_use_cases: int = 2


class DocsCoverageGate(Gate):
    id = "docs.coverage"
    summary = "Every output and column is documented, and the README is complete and not stale"
    Config = DocsConfig

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        product = ctx.product
        readme_path = f"{product.rel_dir}/docs/README.md"
        contract_file = f"{product.rel_dir}/contract.yaml"
        if len(product.spec.use_cases) < ctx.config.min_use_cases:
            yield ctx.finding(
                "DOC005",
                f"{len(product.spec.use_cases)} use case(s) declared, at least "
                f"{ctx.config.min_use_cases} required",
                file=f"{product.rel_dir}/product.yaml",
                hint="List real consumers under use_cases. If there's only one, build a mart.",
            )
        minimum = ctx.config.min_description_length
        for name, output in sorted(product.contract.outputs.items()):
            if len(output.description) < minimum:
                yield ctx.finding(
                    "DOC003", f"Output {name} has no real description", file=contract_file
                )
            for column in output.columns:
                if len(column.description) < minimum:
                    yield ctx.finding(
                        "DOC003",
                        f"{name}.{column.name} needs a description of at least {minimum} chars",
                        file=contract_file,
                    )
        if product.readme is None:
            yield ctx.finding("DOC001", "docs/README.md is missing", file=readme_path)
            return
        headings = re.findall(r"^#+\s+(.+?)\s*$", product.readme, flags=re.M)
        for section in ctx.config.required_sections:
            if section.lower() not in {h.lower() for h in headings}:
                yield ctx.finding(
                    "DOC002", f"README is missing the section '{section}'", file=readme_path
                )
        for match in re.finditer(r"`(\w+)\.(\w+)`", product.readme):
            output_name, column_name = match[1], match[2]
            output = product.contract.outputs.get(output_name)
            if output and output.column(column_name) is None:
                yield ctx.finding(
                    "DOC004",
                    f"README mentions `{output_name}.{column_name}`, which isn't in the contract",
                    file=readme_path,
                    line=product.readme[: match.start()].count("\n") + 1,
                )


class ContractSemverGate(Gate):
    id = "contract.semver"
    summary = "The version bump is at least as large as the contract diff requires"

    def extra_inputs(self, ctx: GateContext) -> object:
        return ctx.project.baseline_version(ctx.product.name, ctx.product.spec.version)

    def run(self, ctx: GateContext) -> GateOutcome:
        name, version = ctx.product.name, ctx.product.spec.version
        findings: list[Finding] = []
        metrics: dict[str, object] = {}
        product_file = f"{ctx.product.rel_dir}/product.yaml"
        released = ctx.project.release_versions(name)
        if released and parse_semver(version) < parse_semver(released[-1]):
            findings.append(
                ctx.finding(
                    "SEMVER002",
                    f"Version {version} is older than released version {released[-1]}",
                    file=product_file,
                )
            )
        baseline = ctx.project.baseline_version(name, version)
        contract = ctx.project.released_contract(name, baseline) if baseline else None
        if baseline and contract:
            changes = diff_contracts(contract, ctx.product.contract)
            required = max((c.bump for c in changes), default=Bump.NONE)
            got = actual_bump(baseline, version)
            metrics = {
                "baseline": baseline,
                "required_bump": required.name,
                "actual_bump": got.name,
                "changes": [f"{c.bump.name}: {c.message}" for c in changes],
            }
            if got < required:
                details = "; ".join(c.message for c in changes if c.bump == required)
                findings.append(
                    ctx.finding(
                        "SEMVER001",
                        f"{version} is a {got.name} bump from {baseline}, but the contract "
                        f"changes require {required.name}: {details}",
                        file=product_file,
                        hint=f"Bump product.yaml to the next {required.name.lower()} version.",
                    )
                )
        return GateOutcome(findings=findings, metrics=metrics)


class ReleaseImmutableGate(Gate):
    id = "contract.immutable"
    summary = "A version that was already released cannot change"

    def cacheable(self, ctx: GateContext) -> bool:
        return False

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        name, version = ctx.product.name, ctx.product.spec.version
        manifest = ctx.project.release_manifest(name, version)
        if manifest and manifest["product_hash"] != ctx.project.product_hash(name):
            yield ctx.finding(
                "SEMVER003",
                f"Version {version} was already released with different content",
                file=f"{ctx.product.rel_dir}/product.yaml",
                hint="Released versions are immutable: bump the version in product.yaml.",
            )


class ConsumersGate(Gate):
    id = "contract.consumers"
    summary = "Downstream products still resolve against this contract, and pin its major version"
    scope = InputScope.PROJECT

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        name = ctx.product.name
        contract_file = f"{ctx.product.rel_dir}/contract.yaml"
        for dependency in ctx.product.spec.consumes.products:
            upstream = ctx.project.products.get(dependency.product)
            if upstream and parse_semver(upstream.spec.version)[0] != dependency.major:
                yield ctx.finding(
                    "CONSUMER001",
                    f"This product pins {upstream.name} major {dependency.major}, but it is at "
                    f"{upstream.spec.version}",
                    file=f"{ctx.product.rel_dir}/product.yaml",
                    hint="Review the upstream change, then update the pin and this product.",
                )
        for consumer in ctx.project.consumers(name):
            analysis = ctx.project_analysis.of(consumer)
            for model in analysis.models.values():
                for table in model.ast.find_all(exp.Table) if model.ast else []:
                    if (
                        table.catalog == "product"
                        and table.db == name
                        and table.name not in ctx.product.contract.outputs
                    ):
                        yield ctx.finding(
                            "CONSUMER002",
                            f"Consumer {consumer} model {model.model.name} reads output "
                            f"{table.name}, which this contract no longer offers",
                            file=contract_file,
                        )
            # A removed column stops the consumer from resolving at all, so its analysis has the
            # precise failure. Report it here too: the producer is who has to know.
            for finding in analysis.findings:
                if finding.rule != "SQL010":
                    continue
                model = next(
                    (m for m in analysis.models.values() if m.model.path == finding.file), None
                )
                if model and any(r.kind == "product" and r.namespace == name for r in model.refs):
                    yield ctx.finding(
                        "CONSUMER002",
                        f"Consumer {consumer} no longer resolves: {finding.message}",
                        file=contract_file,
                        hint="Restore the column, or coordinate a major version with the consumer.",
                    )


class DocExamplesGate(Gate):
    id = "docs.examples"
    summary = "Every SQL example in the README resolves against the contracts, so docs can't rot"

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        readme = ctx.product.readme
        if readme is None:
            return
        file = f"{ctx.product.rel_dir}/docs/README.md"
        schema = schema_for(ctx.project, ctx.product, include_self=True)
        for block in re.finditer(r"```sql\n(.*?)```", readme, flags=re.S):
            line = readme[: block.start()].count("\n") + 1
            try:
                qualify(
                    parse_query(block[1]),
                    schema=schema,
                    dialect=DIALECT,
                    validate_qualify_columns=True,
                    quote_identifiers=False,
                )
            except Exception as exc:  # a broken example is exactly what this gate finds
                yield ctx.finding(
                    "DOC010",
                    f"README SQL example doesn't work: {str(exc).splitlines()[0]}",
                    file=file,
                    line=line,
                )
