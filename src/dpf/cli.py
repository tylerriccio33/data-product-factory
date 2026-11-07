"""The dpf command line. Every command can emit JSON, and exit codes are part of the interface:

0 proven, 1 findings to fix, 2 bad usage or configuration, 3 waiting only on a review.
"""

from __future__ import annotations

import difflib
import json
import sys
from pathlib import Path
from typing import Annotated

import typer
import yaml

from dpf import scaffold
from dpf.codegen import bundle_dir, compile_product, render_bundle, verify_bundle, write_bundle
from dpf.contract_sync import sync_contract
from dpf.contracts import Bump, diff_contracts
from dpf.errors import FactoryError
from dpf.evidence import ensure_deployable, prove, release, write_evidence
from dpf.findings import Status
from dpf.pipeline import (
    FAST_PROFILE,
    FULL_PROFILE,
    PipelineRun,
    effective_pipeline,
    plan_pipeline,
    run_pipeline,
)
from dpf.plugins.bridge import run_summary
from dpf.project import Project, load_project
from dpf.review import build_packet, review_steps
from dpf.sql.analysis import ProjectAnalysis

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Data Product Factory")
contract_app = typer.Typer(no_args_is_help=True, help="Generate and compare contracts")
review_app = typer.Typer(no_args_is_help=True, help="Run the agent review workflow")
plugins_app = typer.Typer(no_args_is_help=True, help="Inspect and create plugins")
new_app = typer.Typer(no_args_is_help=True, help="Scaffold new things")
ci_app = typer.Typer(no_args_is_help=True, help="Wire the factory into a CI system")
catalog_app = typer.Typer(no_args_is_help=True, help="Inspect the source catalogs")
for name, sub in (
    ("contract", contract_app),
    ("review", review_app),
    ("plugins", plugins_app),
    ("new", new_app),
    ("ci", ci_app),
    ("catalog", catalog_app),
):
    app.add_typer(sub, name=name)

Products = Annotated[list[str] | None, typer.Argument(help="Products (default: all)")]
Format = Annotated[str, typer.Option("--format", "-f", help="text, json, sarif, junit, github")]
Output = Annotated[Path | None, typer.Option("--output", "-o", help="Write the report to a file")]
Env = Annotated[str | None, typer.Option("--env", help="Environment from factory.yaml")]
Gates = Annotated[list[str] | None, typer.Option("--gate", "-g", help="Only run these gates")]
AsJson = Annotated[bool, typer.Option("--json", help="Print machine-readable JSON")]


def _emit_run(project: Project, run: PipelineRun, fmt: str, output: Path | None) -> None:
    report = project.registry.reporter(fmt)(run_summary(run))
    if output:
        output.write_text(report + "\n")
    else:
        typer.echo(report)


def _print(document: object) -> None:
    typer.echo(json.dumps(document, indent=2, sort_keys=True, default=str))


@app.command()
def init(directory: Path = typer.Argument(Path()), name: str = typer.Option("factory")) -> None:
    """Create a new factory project."""
    scaffold.init_project(directory, name)
    typer.echo(f"Created factory project in {directory}. Next: dpf new product <name>")


@new_app.command("product")
def new_product(name: str) -> None:
    """Scaffold a product directory."""
    project = load_project()
    directory = scaffold.new_product(project.root / project.config.products_dir, name)
    typer.echo(f"Created {directory}")
    typer.echo(
        f"Next: write models/*.sql, then run dpf contract sync {name} --output <model> --write"
    )


@app.command()
def check(
    products: Products = None,
    fmt: Format = "text",
    output: Output = None,
    env: Env = None,
    gate: Gates = None,
) -> None:
    """The fast inner loop: every static gate, with no reviews."""
    project = load_project()
    run = run_pipeline(project, products, FAST_PROFILE, env, set(gate) if gate else None)
    _emit_run(project, run, fmt, output)
    raise typer.Exit(run.exit_code)


@app.command()
def verify(
    products: Products = None,
    fmt: Format = "text",
    output: Output = None,
    env: Env = None,
) -> None:
    """The whole pipeline, including agent reviews. Records evidence for each product."""
    project = load_project()
    run = run_pipeline(project, products, FULL_PROFILE, env)
    for name in dict.fromkeys(r.product for r in run.results):
        write_evidence(project, name, run)
    _emit_run(project, run, fmt, output)
    raise typer.Exit(run.exit_code)


@app.command("run")
def run_command(
    product: str,
    env: Env = None,
    engine: Annotated[str, typer.Option("--engine", help="Local runtime engine")] = "duckdb",
    as_json: AsJson = False,
) -> None:
    """Run a product's bundle on a local engine with fixtures; publish only if no check fails.

    Exit 0 published, 1 could not run faithfully (missing fixtures, untranspilable SQL), 2 usage
    or missing duckdb, 4 an ERROR check returned rows so nothing was published.
    """
    from dpf.runtime import RuntimeUnavailableError, create_engine
    from dpf.runtime.runner import run_product

    project = load_project()
    if product not in project.products:
        raise FactoryError(f"Unknown product {product!r}")
    env_name = env or project.config.verify_environment
    if env_name not in project.config.environments:
        raise FactoryError(f"Unknown environment {env_name!r}")
    try:
        runtime = create_engine(engine)
    except RuntimeUnavailableError as exc:
        raise FactoryError(str(exc)) from exc
    try:
        report = run_product(project, ProjectAnalysis(project), product, env_name, runtime)
    finally:
        runtime.close()
    if as_json:
        _print(report.to_dict())
    else:
        typer.echo(f"{product} on {report.engine} ({env_name}): {report.status.upper()}")
        for run in report.products:
            typer.echo(f"  {run.product}: {run.status}")
            for check in run.checks:
                mark = {"passed": "ok", "failed": "FAIL", "error": "ERROR"}[check.status]
                typer.echo(f"    [{mark}] {check.id} ({check.severity})")
            for note in run.notes:
                typer.echo(f"    approximation: {note}")
        for issue in report.all_issues:
            typer.echo(
                f"{issue.severity.value.upper()} {issue.rule} {issue.product}: {issue.message}"
            )
        if report.exit_code == 4:
            typer.echo("Not published: fix the failing checks (run `dpf explain RUNTIME004`).")
    raise typer.Exit(report.exit_code)


@app.command("compile")
def compile_command(
    products: Products = None,
    env: Env = None,
    verify_only: Annotated[
        bool, typer.Option("--check", help="Fail if bundles on disk are stale or were edited")
    ] = False,
    as_json: AsJson = False,
) -> None:
    """Generate each product's deployable Trino SQL bundle."""
    project = load_project()
    env_name = env or project.config.verify_environment
    analysis = ProjectAnalysis(project)
    report = []
    exit_code = 0
    for name in products or project.topo_order:
        if name not in project.products:
            raise FactoryError(f"Unknown product {name!r}")
        if not verify_only:
            ensure_deployable(project, name, env_name)
        files = render_bundle(project, analysis, compile_product(project, analysis, name, env_name))
        directory = bundle_dir(project, env_name, name)
        if verify_only:
            problems = verify_bundle(directory)
            problems += [
                f"{path} is stale, recompile"
                for path, content in files.items()
                if (directory / path).is_file() and (directory / path).read_text() != content
            ]
            exit_code = 1 if problems else exit_code
            report.append({"product": name, "directory": str(directory), "problems": problems})
        else:
            write_bundle(directory, files)
            report.append({"product": name, "directory": str(directory), "files": sorted(files)})
    if as_json:
        _print(report)
    else:
        for entry in report:
            problems = entry.get("problems")
            if problems:
                typer.echo(f"{entry['product']}: STALE")
                for problem in problems:
                    typer.echo(f"  {problem}")
            elif verify_only:
                typer.echo(f"{entry['product']}: up to date")
            else:
                typer.echo(
                    f"{entry['product']}: {len(entry['files'])} files in {entry['directory']}"
                )
    raise typer.Exit(exit_code)


@contract_app.command("sync")
def contract_sync(
    product: str,
    output: Annotated[list[str] | None, typer.Option(help="Publish a model as an output")] = None,
    write: Annotated[bool, typer.Option("--write", help="Update contract.yaml")] = False,
) -> None:
    """Generate the contract from the SQL, keeping everything already written by hand."""
    project = load_project()
    if product not in project.products:
        raise FactoryError(f"Unknown product {product!r}")
    text = sync_contract(project, ProjectAnalysis(project), product, output)
    path = project.products[product].directory / "contract.yaml"
    current = path.read_text()
    if write:
        path.write_text(text)
        typer.echo(f"Updated {path}")
        return
    if yaml.safe_load(current) == yaml.safe_load(text):
        typer.echo("Contract is in sync.")
        return
    diff = difflib.unified_diff(
        current.splitlines(), text.splitlines(), "contract.yaml", "generated", lineterm=""
    )
    typer.echo("\n".join(diff))
    raise typer.Exit(1)


@contract_app.command("diff")
def contract_diff(product: str, as_json: AsJson = False) -> None:
    """Compare the contract to its latest release, and report the bump it requires."""
    project = load_project()
    subject = project.products.get(product)
    if subject is None:
        raise FactoryError(f"Unknown product {product!r}")
    baseline = project.baseline_version(product, subject.spec.version)
    old = project.released_contract(product, baseline) if baseline else None
    if old is None:
        typer.echo("No earlier release to compare with.")
        return
    changes = diff_contracts(old, subject.contract)
    required = max((c.bump for c in changes), default=Bump.NONE)
    if as_json:
        _print(
            {
                "baseline": baseline,
                "required_bump": required.name,
                "changes": [{"bump": c.bump.name, "message": c.message} for c in changes],
            }
        )
        return
    typer.echo(f"Compared with {baseline}. Required bump: {required.name}")
    for change in changes:
        typer.echo(f"  {change.bump.name:5} {change.message}")


@app.command()
def lineage(
    product: str,
    column: Annotated[str | None, typer.Argument(help="output or output.column")] = None,
    as_json: AsJson = False,
    pii: Annotated[bool, typer.Option("--pii", help="Where tagged source columns went.")] = False,
) -> None:
    """Show column-level lineage, down to source tables and upstream products."""
    project = load_project()
    if product not in project.products:
        raise FactoryError(f"Unknown product {product!r}")
    if pii:
        _show_pii(project, product, column, as_json)
        return
    analysis = ProjectAnalysis(project).of(product)
    document = {
        output: {c: sorted(str(r) for r in refs) for c, refs in analysis.lineage[output].items()}
        for output in project.products[product].contract.outputs
        if output in analysis.lineage
    }
    if column:
        output_name, _, column_name = column.partition(".")
        document = {output_name: document.get(output_name, {})}
        if column_name:
            document[output_name] = {column_name: document[output_name].get(column_name, [])}
    if as_json:
        _print(document)
        return
    for output_name, columns in document.items():
        typer.echo(output_name)
        for name, refs in columns.items():
            typer.echo(f"  {name} <- {', '.join(refs) or '(derived, no column inputs)'}")


def _show_pii(project: Project, product: str, column: str | None, as_json: bool) -> None:
    from dpf.pii import pii_report

    report = pii_report(project, ProjectAnalysis(project), project.products[product])
    if column:
        output_name, _, column_name = column.partition(".")
        report["columns"] = [
            c
            for c in report["columns"]
            if c["output"] == output_name and (not column_name or c["column"] == column_name)
        ]
    if as_json:
        _print(report)
        return
    for entry in report["columns"]:
        typer.echo(
            f"{entry['output']}.{entry['column']}  [{entry['classification']}]  {entry['status']}"
        )
        for source in entry["sources"]:
            typer.echo(f"  {source['influence']:8} {source['source']} ({source['tag']})")
            for path in source["paths"]:
                typer.echo(f"           {' <- '.join(path)}")
        for found in entry["findings"]:
            waiver = found["waiver"]
            note = f"  waived by {waiver['owner']}: {waiver['reason']}" if waiver else ""
            typer.echo(f"  {found['rule']}: {found['message']}{note}")
    typer.echo(f"{report['summary']}")


@app.command()
def graph(as_json: AsJson = False) -> None:
    """Show products in build order, with their upstreams and consumers."""
    project = load_project()
    document = [
        {
            "product": name,
            "version": project.products[name].spec.version,
            "upstream": project.upstream(name),
            "consumers": project.consumers(name),
            "sources": sorted(project.products[name].spec.consumes.sources),
        }
        for name in project.topo_order
    ]
    if as_json:
        _print(document)
        return
    for entry in document:
        typer.echo(f"{entry['product']} {entry['version']}")
        typer.echo(f"  sources:  {', '.join(entry['sources']) or '-'}")
        typer.echo(f"  upstream: {', '.join(entry['upstream']) or '-'}")
        typer.echo(f"  consumed by: {', '.join(entry['consumers']) or '-'}")


@app.command()
def fmt(products: Products = None) -> None:
    """Autofix sqlfluff style findings (sql.fluff) in the authored model files."""
    from dpf.gates.fluff import FluffConfig, build_config, fix_sql

    project = load_project()
    config = build_config(project.root, FluffConfig())
    changed = 0
    for name in products or sorted(project.products):
        if name not in project.products:
            raise FactoryError(f"Unknown product {name!r}")
        for model in project.products[name].models.values():
            fixed = fix_sql(config, model.sql, model.path)
            if fixed != model.sql:
                (project.root / model.path).write_text(fixed)
                typer.echo(f"formatted {model.path}")
                changed += 1
    typer.echo(f"{changed} file(s) changed. Run `dpf check` to see what remains.")


@app.command()
def explain(rule: str) -> None:
    """Explain a finding's rule and how to fix it."""
    project = load_project()
    doc = project.registry.rule_docs.get(rule.upper())
    if doc is None:
        raise FactoryError(f"No documentation for rule {rule!r}")
    typer.echo(f"{doc.id}: {doc.summary}")
    if doc.explanation:
        typer.echo(f"\n{doc.explanation}")
    if doc.fix:
        typer.echo(f"\nFix: {doc.fix}")


@catalog_app.command("show")
def catalog_show(
    ref: Annotated[str | None, typer.Argument(help="catalog or catalog.table")] = None,
    as_json: AsJson = False,
) -> None:
    """List source tables, or show one table's columns."""
    project = load_project()
    catalog_name, _, table_name = (ref or "").partition(".")
    tables = [
        (catalog.name, table)
        for catalog in project.catalogs.values()
        for table in catalog.tables.values()
        if (not catalog_name or catalog.name == catalog_name)
        and (not table_name or table.name == table_name)
    ]
    if as_json:
        _print([{"catalog": c, **t.model_dump(mode="json")} for c, t in tables])
        return
    for catalog, table in tables:
        modeled = "modeled" if table.modeled else "UNMODELED"
        typer.echo(f"source.{catalog}.{table.name}  [{table.kind}, {modeled}] -> {table.physical}")
        if table_name:
            for column in table.columns:
                tags = f"  {column.tags}" if column.tags else ""
                typer.echo(f"  {column.name} {column.type}{tags}  {column.description}")


@review_app.command("packet")
def review_packet(
    product: str,
    step: Annotated[str, typer.Option(help="The rubric to review against")],
    out: Annotated[Path | None, typer.Option(help="Where to write the packet")] = None,
    env: Env = None,
) -> None:
    """Write the hashed packet that a reviewing agent works from."""
    project = load_project()
    if product not in project.products:
        raise FactoryError(f"Unknown product {product!r}")
    steps = review_steps(project, effective_pipeline(project))
    if step not in steps:
        raise FactoryError(f"Unknown review step {step!r}. Pipeline steps: {', '.join(steps)}")
    packet = build_packet(
        project,
        ProjectAnalysis(project),
        product,
        project.registry.rubric(step),
        env or project.config.verify_environment,
        steps[: steps.index(step)],
    )
    path = out or project.state_dir / "reviews" / product / f"{step}.packet.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(packet, indent=2, sort_keys=True) + "\n")
    typer.echo(f"packet: {path}")
    typer.echo(f"packet_hash: {packet['packet_hash']}")
    typer.echo(f"write your verdict to: {packet['verdict_path']}")


@review_app.command("status")
def review_status(products: Products = None, env: Env = None, as_json: AsJson = False) -> None:
    """Show which review verdicts are missing, stale, or valid."""
    project = load_project()
    pipeline = effective_pipeline(project)
    gates = {
        gate.gate_id
        for stage in pipeline.stages
        for gate in stage.gates
        if gate.uses == "review.agent"
    }
    run = run_pipeline(project, products, FULL_PROFILE, env, gates)
    document = [
        {
            "product": r.product,
            "gate": r.gate_id,
            "status": r.status.value,
            "next": r.next_action,
            "findings": [f.message for f in r.findings],
        }
        for r in run.results
    ]
    if as_json:
        _print(document)
    else:
        for entry in document:
            typer.echo(f"{entry['product']}/{entry['gate']}: {entry['status']}")
            for message in entry["findings"]:
                typer.echo(f"  {message}")
    raise typer.Exit(run.exit_code)


@app.command("prove")
def prove_command(product: str, env: Env = None) -> None:
    """Check, without re-running anything, that recorded evidence still matches the inputs."""
    project = load_project()
    if product not in project.products:
        raise FactoryError(f"Unknown product {product!r}")
    result = prove(project, product, env)
    _print(result)
    raise typer.Exit(0 if result["valid"] else 1)


@app.command("release")
def release_command(product: str, env: Env = None) -> None:
    """Cut an immutable release, once the whole pipeline passes."""
    project = load_project()
    if product not in project.products:
        raise FactoryError(f"Unknown product {product!r}")
    directory = release(project, product, env)
    typer.echo(f"Released {product} to {directory}")


@plugins_app.command("list")
def plugins_list(as_json: AsJson = False) -> None:
    """Show every registered extension and the plugin that provided it."""
    project = load_project()
    registry = project.registry
    document = {
        "plugins": registry.plugin_identities,
        "gates": {
            gate_id: {
                "plugin": entry.plugin,
                "kind": entry.value.kind.value,
                "summary": entry.value.summary,
            }
            for gate_id, entry in sorted(registry.gates.items())
        },
        "lint_rules": {k: v.plugin for k, v in sorted(registry.lint_rules.items())},
        "catalog_adapters": {k: v.plugin for k, v in sorted(registry.catalog_adapters.items())},
        "artifacts": {k: v.plugin for k, v in sorted(registry.artifacts.items())},
        "rubrics": {k: v.plugin for k, v in sorted(registry.rubrics.items())},
        "reporters": {k: v.plugin for k, v in sorted(registry.reporters.items())},
    }
    if as_json:
        _print(document)
        return
    typer.echo("Gates:")
    for gate_id, info in document["gates"].items():
        typer.echo(f"  {gate_id:22} {info['kind']:13} [{info['plugin']}] {info['summary']}")
    for section in ("lint_rules", "catalog_adapters", "artifacts", "rubrics", "reporters"):
        typer.echo(f"{section.replace('_', ' ').capitalize()}:")
        for key, plugin in document[section].items():
            typer.echo(f"  {key:28} [{plugin}]")
    typer.echo("Pipeline:")
    for planned in plan_pipeline(project, FULL_PROFILE):
        typer.echo(f"  {planned.stage.name:8} {planned.config.gate_id}")


@plugins_app.command("new")
def plugins_new(name: str) -> None:
    """Scaffold a plugin with a gate and a lint rule."""
    project = load_project()
    path = scaffold.new_plugin(project.root, name)
    typer.echo(f"Created {path}. Enable it under plugins: in factory.yaml.")


@ci_app.command("github")
def ci_github() -> None:
    """Generate a GitHub Actions workflow with SARIF upload."""
    project = load_project()
    path = scaffold.write_github_workflow(project.root)
    typer.echo(f"Created {path}")


__all__ = ["Status", "app", "main"]


def main() -> None:
    try:
        app()
    except FactoryError as exc:
        typer.echo(f"error: {exc}", err=True)
        sys.exit(2)
