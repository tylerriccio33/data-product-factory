"""Write-audit-publish on a local engine: setup, build, every check, then publish if clean."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dpf.codegen import (
    CompiledProduct,
    Naming,
    compile_product,
    parse_checks,
    render_bundle,
    split_script,
)
from dpf.findings import Severity
from dpf.project import Project
from dpf.runtime import Engine, create_engine, snapshots
from dpf.runtime.fixtures import (
    FixtureError,
    fixture_path,
    fixture_statements,
    load_fixture,
)
from dpf.runtime.transpile import TranspileError, transpile
from dpf.sql.analysis import ProjectAnalysis

SAMPLE_ROWS = 5

PUBLISHED = "published"
BLOCKED = "blocked"  # ran fully, an ERROR check returned rows, nothing was published
FAILED = "failed"  # could not be run faithfully: fixtures, transpile, or engine errors
NOT_RUN = "not_run"  # an upstream product did not publish


@dataclass
class Issue:
    rule: str
    severity: Severity
    message: str
    product: str
    phase: str = ""
    file: str | None = None


@dataclass
class CheckResult:
    id: str
    kind: str
    severity: str
    description: str
    status: str  # passed | failed | error
    violations: int = 0
    sample: list[list[Any]] = field(default_factory=list)
    error: str | None = None

    @property
    def blocking(self) -> bool:
        return self.status == "error" or (self.status == "failed" and self.severity == "error")


@dataclass
class ProductRun:
    product: str
    status: str = NOT_RUN
    statements: dict[str, int] = field(default_factory=dict)
    checks: list[CheckResult] = field(default_factory=list)
    published: bool = False
    notes: list[str] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)


@dataclass
class RunReport:
    product: str
    env: str
    engine: str
    products: list[ProductRun] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)  # problems before any product ran
    written: list[Path] = field(default_factory=list)  # snapshots written by --update-snapshots

    @property
    def status(self) -> str:
        statuses = {p.status for p in self.products}
        if self.issues or FAILED in statuses or not self.products:
            return FAILED
        return BLOCKED if BLOCKED in statuses or NOT_RUN in statuses else PUBLISHED

    @property
    def exit_code(self) -> int:
        code = {PUBLISHED: 0, BLOCKED: 4}.get(self.status, 1)
        # A published run that does not match its snapshots is still a failed test.
        return 1 if code == 0 and any(i.phase == "snapshot" for i in self.all_issues) else code

    @property
    def all_issues(self) -> list[Issue]:
        return [*self.issues, *(i for p in self.products for i in p.issues)]


class _Session:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.notes: set[str] = set()

    def run(self, statement: str) -> list[tuple]:
        sql, notes = transpile(statement, self.engine.dialect)
        self.notes.update(notes)
        return self.engine.execute(sql)


def _load_sources(
    project: Project, name: str, naming: Naming, session: _Session, report: RunReport
) -> None:
    fixtures = []
    for ref in project.closure_sources(name):
        table = project.source_table(ref)
        if table is None:
            continue
        path = fixture_path(project, ref)
        if not path.is_file():
            report.issues.append(
                Issue(
                    "RUNTIME002",
                    Severity.ERROR,
                    f"No fixture for source {ref}: expected {path.relative_to(project.root)}",
                    name,
                    "fixtures",
                )
            )
            continue
        try:
            fixtures.append(
                (load_fixture(project, ref, table), naming.source_parts(table.physical))
            )
        except FixtureError as exc:
            report.issues.append(Issue("RUNTIME005", Severity.ERROR, str(exc), name, "fixtures"))
    if report.issues:
        return
    for catalog in sorted({naming.env.catalog, *(parts[0] for _, parts in fixtures)}):
        session.engine.attach(catalog)
    for fixture, parts in fixtures:
        for statement in fixture_statements(fixture, parts):
            try:
                session.run(statement)
            except Exception as exc:
                report.issues.append(
                    Issue(
                        "RUNTIME005",
                        Severity.ERROR,
                        f"Fixture {fixture.ref} could not be loaded: {_brief(exc)}",
                        name,
                        "fixtures",
                    )
                )
                return


def _brief(exc: Exception) -> str:
    return " ".join(str(exc).split())[:400]


def _run_phase(session: _Session, run: ProductRun, phase: str, statements: list[str]) -> bool:
    for index, statement in enumerate(statements, start=1):
        try:
            session.run(statement)
        except TranspileError as exc:
            reason = f"cannot be transpiled faithfully: {exc}"
        except Exception as exc:
            reason = f"failed in the engine: {_brief(exc)}"
        else:
            run.statements[phase] = index
            continue
        head = " ".join(statement.split())[:120]
        run.issues.append(
            Issue(
                "RUNTIME003",
                Severity.ERROR,
                f"{phase} statement {index} {reason} (statement: {head})",
                run.product,
                phase,
            )
        )
        return False
    return True


def _run_checks(session: _Session, run: ProductRun, script: str) -> None:
    for meta, sql in parse_checks(script):
        check = CheckResult(
            meta["id"], meta["kind"], meta["severity"], meta["description"], "passed"
        )
        try:
            rows = session.run(sql)
        except TranspileError as exc:
            check.status, check.error = "error", f"cannot be transpiled faithfully: {exc}"
        except Exception as exc:
            check.status, check.error = "error", f"failed in the engine: {_brief(exc)}"
        else:
            if rows:
                check.status, check.violations = "failed", len(rows)
                check.sample = [list(r) for r in rows[:SAMPLE_ROWS]]
        run.checks.append(check)
        if check.status == "error":
            run.issues.append(
                Issue(
                    "RUNTIME006",
                    Severity.ERROR,
                    f"Check {check.id} {check.error}",
                    run.product,
                    "checks",
                )
            )
        elif check.status == "failed":
            severity = Severity(check.severity)
            run.issues.append(
                Issue(
                    "RUNTIME004",
                    severity,
                    f"Check {check.id} returned {check.violations} violating row(s): "
                    f"{check.description}. Sample: {check.sample}",
                    run.product,
                    "checks",
                )
            )


def _run_one(
    session: _Session, project: Project, analysis: ProjectAnalysis, name: str, env: str
) -> ProductRun:
    run = ProductRun(name)
    compiled: CompiledProduct = compile_product(project, analysis, name, env)
    # The bundle's own text is what runs, so what is tested is what would be deployed.
    files = render_bundle(project, analysis, compiled)
    for phase, file in (("setup", "01_setup.sql"), ("build", "02_build.sql")):
        if not _run_phase(session, run, phase, split_script(files[file])):
            run.status = FAILED
            run.notes = sorted(session.notes)
            return run
    _run_checks(session, run, files["03_checks.sql"])
    if any(c.blocking for c in run.checks):
        run.status = FAILED if any(c.status == "error" for c in run.checks) else BLOCKED
        run.notes = sorted(session.notes)
        return run
    if not _run_phase(session, run, "publish", split_script(files["04_publish.sql"])):
        run.status = FAILED
    else:
        run.status, run.published = PUBLISHED, True
    run.notes = sorted(session.notes)
    return run


def run_product(
    project: Project, analysis: ProjectAnalysis, name: str, env: str, engine: Engine
) -> RunReport:
    """Run a product and everything upstream of it, stopping a product if its checks fail."""
    environment = project.config.environments[env]
    naming = Naming(environment)
    report = RunReport(name, env, engine.name)
    session = _Session(engine)
    _load_sources(project, name, naming, session, report)
    if report.issues:
        return report
    for current in [*project.closure(name), name]:
        blockers = [p.product for p in report.products if not p.published]
        if blockers:
            skipped = ProductRun(current)
            skipped.issues.append(
                Issue(
                    "RUNTIME007",
                    Severity.ERROR,
                    f"Not run: upstream {blockers[0]} did not publish",
                    current,
                )
            )
            report.products.append(skipped)
            continue
        report.products.append(_run_one(session, project, analysis, current, env))
    return report


def run_on_duckdb(
    project: Project,
    analysis: ProjectAnalysis,
    name: str,
    env: str,
    update_snapshots: bool = False,
) -> RunReport:
    """What `dpf test` does for one product. Raises RuntimeUnavailableError without duckdb.

    If the product published, its outputs are compared with the committed snapshots in the same
    session (or written over them with `update_snapshots`); see dpf/runtime/snapshots.py.
    """
    engine = create_engine("duckdb")
    try:
        report = run_product(project, analysis, name, env, engine)
        own = next((p for p in report.products if p.product == name), None)
        if report.status != PUBLISHED or own is None or not own.published:
            return report
        outputs = snapshots.read_outputs(engine, project, name, env)
        if update_snapshots:
            report.written = snapshots.write(project, name, outputs)
            return report
        for rule, message, file in snapshots.compare(project, name, outputs):
            own.issues.append(Issue(rule, Severity.ERROR, message, name, "snapshot", file))
        return report
    finally:
        engine.close()
