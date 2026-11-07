"""The dpf command line: init, lint, test, sync. Exit codes are part of the interface:

0 clean, 1 findings to fix (or stale output), 2 bad usage or configuration, 4 (`dpf test` only)
a check blocked publishing.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Annotated

import typer
import yaml

from dpf import __version__, inspection, scaffold
from dpf.checklist import build_checklist, render
from dpf.codegen import (
    bundle_dir,
    bundle_problems,
    compile_product,
    render_bundle,
    write_bundle,
)
from dpf.contract_sync import sync_contract
from dpf.errors import FactoryError
from dpf.pipeline import LINT_SKIPS, run_pipeline
from dpf.plugins.bridge import run_summary
from dpf.project import Project, load_project
from dpf.sql.analysis import ProjectAnalysis

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Data Product Factory")

Products = Annotated[list[str] | None, typer.Argument(help="Products (default: all)")]
Format = Annotated[str, typer.Option("--format", "-f", help="text, json, sarif, junit, github")]
Output = Annotated[Path | None, typer.Option("--output", "-o", help="Write the report to a file")]
Env = Annotated[str | None, typer.Option("--env", help="Environment from factory.yaml")]
Gates = Annotated[list[str] | None, typer.Option("--gate", "-g", help="Only run these gates")]
AsJson = Annotated[bool, typer.Option("--json", help="Print machine-readable JSON")]


def _version(value: bool) -> None:
    if value:
        typer.echo(f"dpf {__version__}")
        raise typer.Exit()


@app.callback()
def _root(
    version: Annotated[
        bool, typer.Option("--version", callback=_version, is_eager=True, help="Show the version")
    ] = False,
) -> None:
    """Data Product Factory: SQL and a YAML contract in, a checked Trino bundle out."""


def _print(document: object) -> None:
    typer.echo(json.dumps(document, indent=2, sort_keys=True, default=str))


def _known(project: Project, products: list[str] | None) -> list[str]:
    names = products or project.topo_order
    for name in names:
        if name not in project.products:
            raise FactoryError(f"Unknown product {name!r}. Known: {sorted(project.products)}")
    return names


@app.command()
def init(
    name: Annotated[str, typer.Argument(help="Product name, or plugin name with --plugin")],
    plugin: Annotated[
        bool, typer.Option("--plugin", help="Write a plugin instead of a product")
    ] = False,
) -> None:
    """Set up the project and its first product, or add a product to the project in the cwd.

    A new project also gets an example source catalog and fixture to replace with real ones.

    With --plugin, write a plugin with a working lint rule and say how to enable it.
    """
    cwd = Path.cwd()
    if plugin:
        project = load_project()
        path = scaffold.new_plugin(project.root, name)
        typer.echo(f"Created {path}")
        typer.echo("Enable it in factory.yaml:")
        typer.echo(f"  plugins:\n    - path: {path.relative_to(project.root).as_posix()}")
        typer.echo(f"Then `dpf lint` reports {name.upper()}001 for every model without a comment.")
        return
    if (cwd / "factory.yaml").is_file():
        project = load_project(cwd)
        directory = scaffold.new_product(project.root / project.config.products_dir, name)
    else:
        scaffold.init_project(cwd, cwd.name)
        directory = scaffold.new_product(cwd / "products", name)
        typer.echo(f"Created factory project {cwd.name!r} in {cwd}")
        typer.echo("Created an example source catalog: catalogs/example.yaml, fixtures/example/")
    typer.echo(f"Created {directory}")
    model = os.path.relpath(directory / "models" / f"{name}.sql", cwd)
    typer.echo(f"Edit {model}, then run `dpf done` to see what is left.")


@app.command()
def lint(
    products: Products = None,
    fmt: Format = "text",
    output: Output = None,
    env: Env = None,
    gate: Gates = None,
    fix: Annotated[
        bool, typer.Option("--fix", help="Autofix sqlfluff style findings first")
    ] = False,
) -> None:
    """Run every static, policy, and plugin gate over the products."""
    project = load_project()
    names = _known(project, products)
    if fix:
        _fix_style(project, names)
        project = load_project()
    run = run_pipeline(project, names, env, set(gate) if gate else None, LINT_SKIPS)
    report = project.registry.reporter(fmt)(run_summary(run))
    if output:
        output.write_text(report + "\n")
    else:
        typer.echo(report)
    raise typer.Exit(run.exit_code)


def _fix_style(project: Project, names: list[str]) -> None:
    from dpf.gates.fluff import FluffConfig, build_config, fix_sql

    config = build_config(project.root, FluffConfig())
    for name in names:
        for model in project.products[name].models.values():
            fixed = fix_sql(config, model.sql, model.path)
            if fixed != model.sql:
                (project.root / model.path).write_text(fixed)
                typer.echo(f"formatted {model.path}", err=True)


@app.command("test")
def run_tests(
    product: Annotated[str | None, typer.Argument(help="Product (default: all)")] = None,
    env: Env = None,
    as_json: AsJson = False,
) -> None:
    """Run a product's bundle on DuckDB with fixtures; publish only if no ERROR check fails.

    Exit 0 published, 1 could not run faithfully (missing fixtures, untranspilable SQL), 2 usage
    or missing duckdb, 4 an ERROR check returned rows so nothing was published.
    """
    from dpf.runtime.runner import run_on_duckdb

    project = load_project()
    names = _known(project, [product] if product else None)
    env_name = env or project.config.verify_environment
    if env_name not in project.config.environments:
        raise FactoryError(f"Unknown environment {env_name!r}")
    analysis = ProjectAnalysis(project)
    reports = []
    for name in names:
        reports.append(run_on_duckdb(project, analysis, name, env_name))
    if as_json:
        _print(reports[0].to_dict() if product else [r.to_dict() for r in reports])
    else:
        for report in reports:
            _echo_test_report(report, env_name)
    codes = {r.exit_code for r in reports}
    raise typer.Exit(4 if 4 in codes else max(codes))


def _echo_test_report(report, env_name: str) -> None:
    typer.echo(f"{report.product} on {report.engine} ({env_name}): {report.status.upper()}")
    for run in report.products:
        typer.echo(f"  {run.product}: {run.status}")
        for check in run.checks:
            mark = {"passed": "ok", "failed": "FAIL", "error": "ERROR"}[check.status]
            typer.echo(f"    [{mark}] {check.id} ({check.severity})")
        for note in run.notes:
            typer.echo(f"    approximation: {note}")
    for issue in report.all_issues:
        typer.echo(f"{issue.severity.value.upper()} {issue.rule} {issue.product}: {issue.message}")
    if report.exit_code == 4:
        typer.echo("Not published: fix the failing checks (`dpf done --explain RUNTIME004`).")


@app.command()
def sync(
    products: Products = None,
    env: Env = None,
    check: Annotated[
        bool,
        typer.Option("--check", help="Write nothing; exit 1 if the contract or bundle is stale"),
    ] = False,
    as_json: AsJson = False,
) -> None:
    """Update each contract from its SQL, then write each product's Trino bundle to target/.

    Hand-written contract fields are kept; a type that cannot be proven is written as UNKNOWN.
    Outputs are the entries under `outputs:` in contract.yaml: add one to publish another model.
    """
    project = load_project()
    env_name = env or project.config.verify_environment
    if env_name not in project.config.environments:
        raise FactoryError(f"Unknown environment {env_name!r}")
    names = _known(project, products)
    report: dict[str, dict] = {name: {"stale": [], "files": []} for name in names}

    for name in [n for n in project.topo_order if n in names]:
        path = project.products[name].directory / "contract.yaml"
        text = sync_contract(project, ProjectAnalysis(project), name)
        if yaml.safe_load(path.read_text()) == yaml.safe_load(text):
            continue
        report[name]["stale"].append("contract.yaml differs from the SQL")
        if not check:
            path.write_text(text)
            project = load_project()  # downstream products resolve against the new contract

    analysis = ProjectAnalysis(project)
    for name in names:
        entry = report[name]
        entry["unpublished"] = sorted(
            set(project.products[name].models) - set(project.products[name].contract.outputs)
        )
        if check:
            entry["stale"] += bundle_problems(project, analysis, name, env_name)
            continue
        files = render_bundle(project, analysis, compile_product(project, analysis, name, env_name))
        directory = bundle_dir(project, env_name, name)
        write_bundle(directory, files)
        entry["files"] = sorted(files)
        entry["directory"] = str(directory)
    stale = any(entry["stale"] for entry in report.values())
    if as_json:
        _print(report)
    else:
        for name, entry in report.items():
            if check:
                typer.echo(f"{name}: {'STALE' if entry['stale'] else 'up to date'}")
                for problem in entry["stale"]:
                    typer.echo(f"  {problem}")
            else:
                updated = " (contract updated)" if entry["stale"] else ""
                typer.echo(f"{name}: {len(entry['files'])} files in {entry['directory']}{updated}")
            if entry["unpublished"]:
                typer.echo(
                    f"  not published (intermediate): {', '.join(entry['unpublished'])}. "
                    f"To publish one, add it under `outputs:` in "
                    f"{project.products[name].rel_dir}/contract.yaml"
                )
    raise typer.Exit(1 if check and stale else 0)


_MODES = ("explain", "lineage", "pii", "graph", "catalog", "diff")


@app.command()
def done(
    args: Annotated[
        list[str] | None,
        typer.Argument(
            help="PRODUCT (default: all). With --lineage or --pii, then OUTPUT[.COLUMN]. "
            "With --diff, then REF. With --catalog, SOURCE instead of PRODUCT.",
            show_default=False,
        ),
    ] = None,
    env: Env = None,
    as_json: AsJson = False,
    explain: Annotated[
        str | None, typer.Option("--explain", metavar="RULE", help="Explain a rule and its fix")
    ] = None,
    lineage: Annotated[bool, typer.Option("--lineage", help="Column lineage of PRODUCT")] = False,
    pii: Annotated[bool, typer.Option("--pii", help="Where tagged source columns went")] = False,
    graph: Annotated[bool, typer.Option("--graph", help="Products in build order")] = False,
    catalog: Annotated[bool, typer.Option("--catalog", help="Source tables")] = False,
    diff: Annotated[
        bool, typer.Option("--diff", help="Contract changes since a git ref, and the bump")
    ] = False,
) -> None:
    """What is finished and what is left, with the exact next action. Writes nothing.

    Exit 0 only when every product is complete. Done means the static checks and the DuckDB
    fixture run passed; nothing has run on Trino. The other flags print one view and exit.
    """
    chosen = [
        mode
        for mode, on in zip(
            _MODES, (explain is not None, lineage, pii, graph, catalog, diff), strict=True
        )
        if on
    ]
    if len(chosen) > 1:
        raise FactoryError(f"Use one of --{', --'.join(_MODES)}, not {' and '.join(chosen)}.")
    positional = args or []
    limits = {None: 1, "explain": 0, "lineage": 2, "pii": 2, "graph": 0, "catalog": 1, "diff": 2}
    mode = chosen[0] if chosen else None
    if len(positional) > limits[mode]:
        raise FactoryError(f"Unexpected argument {positional[limits[mode]]!r}.")
    needs_product = mode in {"lineage", "pii", "diff"}
    if needs_product and not positional:
        raise FactoryError(f"--{mode} needs a PRODUCT: `dpf done PRODUCT --{mode}`.")

    project = load_project()
    if mode is None:
        checklist = build_checklist(project, _known(project, positional[:1]), env)
        _print(checklist.to_dict()) if as_json else typer.echo(render(checklist))
        raise typer.Exit(checklist.exit_code)
    _inspect(project, mode, positional, explain, as_json)


def _inspect(
    project: Project, mode: str, positional: list[str], explain: str | None, as_json: bool
) -> None:
    second = positional[1] if len(positional) > 1 else None
    if mode == "explain":
        document: object = inspection.explain_rule(project, explain or "")
        text = inspection.render_rule(document)  # type: ignore[arg-type]
    elif mode == "lineage":
        document = inspection.lineage_document(project, _known(project, positional[:1])[0], second)
        text = inspection.render_lineage(document)  # type: ignore[arg-type]
    elif mode == "pii":
        document = inspection.pii_document(project, _known(project, positional[:1])[0], second)
        text = inspection.render_pii(document)  # type: ignore[arg-type]
    elif mode == "graph":
        document = inspection.graph_document(project)
        text = inspection.render_graph(document)  # type: ignore[arg-type]
    elif mode == "catalog":
        document = inspection.catalog_document(project, positional[0] if positional else None)
        text = inspection.render_catalog(document)  # type: ignore[arg-type]
    else:
        document = inspection.diff_document(project, _known(project, positional[:1])[0], second)
        text = inspection.render_diff(document)  # type: ignore[arg-type]
    _print(document) if as_json else typer.echo(text)


def main() -> None:
    try:
        app()
    except FactoryError as exc:
        typer.echo(f"error: {exc}", err=True)
        sys.exit(2)
