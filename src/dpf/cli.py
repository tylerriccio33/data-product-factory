"""The dpf command line: init, lint, test, sync. Exit codes are part of the interface:

0 clean, 1 findings to fix (or stale output), 2 bad usage or configuration, 4 (`dpf test` only)
a check blocked publishing.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Annotated

import typer
import yaml

from dpf import __version__, inspection, scaffold, style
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
from dpf.project import Project, load_project
from dpf.report import text_report
from dpf.sql.analysis import ProjectAnalysis

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Data Product Factory")

Products = Annotated[list[str] | None, typer.Argument(help="Products (default: all)")]
Output = Annotated[Path | None, typer.Option("--output", "-o", help="Write the report to a file")]
Env = Annotated[str | None, typer.Option("--env", help="Environment from factory.yaml")]
Gates = Annotated[list[str] | None, typer.Option("--gate", "-g", help="Only run these gates")]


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
        typer.echo(f"Created factory project {cwd.name!r} (named after this directory) in {cwd}")
        typer.echo("Created an example source catalog: catalogs/example.yaml, fixtures/example/")
    typer.echo(f"Created {directory}")
    model = os.path.relpath(directory / "models" / f"{name}.sql", cwd)
    typer.echo(f"Edit {model}, then run `dpf done` to see what is left.")


@app.command()
def lint(
    products: Products = None,
    output: Output = None,
    env: Env = None,
    gate: Gates = None,
    fix: Annotated[
        bool, typer.Option("--fix", help="Autofix sqlfluff style findings first")
    ] = False,
) -> None:
    """Run every static gate of every plugin over the products."""
    project = load_project()
    names = _known(project, products)
    fixed = None
    if fix:
        fixed = _fix_style(project, names)
        project = load_project()
    run = run_pipeline(project, names, env, set(gate) if gate else None, LINT_SKIPS)
    if output:
        with style.plain():
            output.write_text(text_report(run, fixed) + "\n")
    else:
        style.echo(text_report(run, fixed))
    raise typer.Exit(run.exit_code)


def _fix_style(project: Project, names: list[str]) -> int:
    """Rewrite style findings in place; return how many files changed."""
    from dpf.plugins.builtin.fluff import FluffConfig, build_config, fix_sql

    config = build_config(project.root, FluffConfig())
    count = 0
    for name in names:
        for model in project.products[name].models.values():
            fixed = fix_sql(config, model.sql, model.path)
            if fixed != model.sql:
                (project.root / model.path).write_text(fixed)
                style.echo(f"{style.good('fixed')} {model.path}", err=True)
                count += 1
    return count


@app.command("test")
def run_tests(
    product: Annotated[str | None, typer.Argument(help="Product (default: all)")] = None,
    env: Env = None,
    update_snapshots: Annotated[
        bool,
        typer.Option(
            "--update-snapshots",
            help="Write products/<product>/snapshots/<output>.csv from a run that published",
        ),
    ] = False,
) -> None:
    """Run a product's bundle on DuckDB with fixtures; publish only if no ERROR check fails.

    A run that published is compared with products/<product>/snapshots/*.csv (exit 1 on a
    mismatch); `--update-snapshots` writes them instead. Review the CSVs, then commit them.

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
        reports.append(run_on_duckdb(project, analysis, name, env_name, update_snapshots))
    for report in reports:
        _echo_test_report(report, env_name)
        for path in report.written:
            typer.echo(f"wrote {path.relative_to(project.root)}")
    codes = {r.exit_code for r in reports}
    raise typer.Exit(4 if 4 in codes else max(codes))


_RUN_COLOR = {"published": "green", "passed": "green", "blocked": "red", "failed": "red"}


def _echo_test_report(report, env_name: str) -> None:
    status = style.paint(report.status.upper(), _RUN_COLOR.get(report.status, "yellow"), bold=True)
    style.echo(f"{style.bold(report.product)} on {report.engine} ({env_name}): {status}")
    for run in report.products:
        color = _RUN_COLOR.get(run.status)
        style.echo(f"  {run.product}: {style.paint(run.status, color) if color else run.status}")
        for check in run.checks:
            mark, color = {
                "passed": ("ok", "green"),
                "failed": ("FAIL", "red"),
                "error": ("ERROR", "red"),
            }[check.status]
            style.echo(f"    [{style.paint(mark, color, bold=True)}] {check.id} ({check.severity})")
        for note in run.notes:
            style.echo(f"    approximation: {note}")
    for issue in report.all_issues:
        level = style.paint(issue.severity.value.upper(), "red", bold=True)
        style.echo(f"{level} {issue.rule} {issue.product}: {issue.message}")
    if report.exit_code == 4:
        style.echo(
            style.bad("Not published: fix the failing checks (`dpf done --explain RUNTIME004`).")
        )


@app.command()
def sync(
    products: Products = None,
    env: Env = None,
    check: Annotated[
        bool,
        typer.Option("--check", help="Write nothing; exit 1 if the contract or bundle is stale"),
    ] = False,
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
        style.echo(render(checklist))
        raise typer.Exit(checklist.exit_code)
    _inspect(project, mode, positional, explain)


def _inspect(project: Project, mode: str, positional: list[str], explain: str | None) -> None:
    second = positional[1] if len(positional) > 1 else None
    if mode == "explain":
        text = inspection.render_rule(inspection.explain_rule(project, explain or ""))
    elif mode == "graph":
        text = inspection.render_graph(inspection.graph_document(project))
    elif mode == "catalog":
        ref = positional[0] if positional else None
        text = inspection.render_catalog(inspection.catalog_document(project, ref))
    else:
        build, show = {
            "lineage": (inspection.lineage_document, inspection.render_lineage),
            "pii": (inspection.pii_document, inspection.render_pii),
            "diff": (inspection.diff_document, inspection.render_diff),
        }[mode]
        text = show(build(project, _known(project, positional[:1])[0], second))
    typer.echo(text)


def main() -> None:
    try:
        app()
    except FactoryError as exc:
        typer.echo(f"error: {exc}", err=True)
        sys.exit(2)
