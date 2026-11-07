"""Write-audit-publish on a local engine: setup, build, every check, then publish if clean."""

from __future__ import annotations

from dataclasses import dataclass, field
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
from dpf.runtime import Engine, create_engine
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "severity": self.severity.value,
            "message": self.message,
            "product": self.product,
            "phase": self.phase,
        }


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

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "severity": self.severity,
            "description": self.description,
            "status": self.status,
            "violations": self.violations,
            "sample": self.sample,
            "error": self.error,
        }


@dataclass
class ProductRun:
    product: str
    status: str = NOT_RUN
    statements: dict[str, int] = field(default_factory=dict)
    checks: list[CheckResult] = field(default_factory=list)
    published: bool = False
    notes: list[str] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "product": self.product,
            "status": self.status,
            "published": self.published,
            "statements_run": self.statements,
            "checks": [c.to_dict() for c in self.checks],
            "approximations": self.notes,
            "issues": [i.to_dict() for i in self.issues],
        }


@dataclass
class RunReport:
    product: str
    env: str
    engine: str
    products: list[ProductRun] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)  # problems before any product ran

    @property
    def status(self) -> str:
        statuses = {p.status for p in self.products}
        if self.issues or FAILED in statuses or not self.products:
            return FAILED
        return BLOCKED if BLOCKED in statuses or NOT_RUN in statuses else PUBLISHED

    @property
    def exit_code(self) -> int:
        return {PUBLISHED: 0, BLOCKED: 4}.get(self.status, 1)

    @property
    def all_issues(self) -> list[Issue]:
        return [*self.issues, *(i for p in self.products for i in p.issues)]

    def to_dict(self) -> dict[str, Any]:
        return {
            "product": self.product,
            "env": self.env,
            "engine": self.engine,
            "status": self.status,
            "exit_code": self.exit_code,
            "issues": [i.to_dict() for i in self.issues],
            "products": [p.to_dict() for p in self.products],
        }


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


def run_on_duckdb(project: Project, analysis: ProjectAnalysis, name: str, env: str) -> RunReport:
    """What `dpf test` does for one product. Raises RuntimeUnavailableError without duckdb."""
    engine = create_engine("duckdb")
    try:
        return run_product(project, analysis, name, env, engine)
    finally:
        engine.close()
