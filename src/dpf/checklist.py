"""`dpf done`: what is finished and what is left, derived from real gate and run results.

Nothing here re-implements a check. Every gate (the DuckDB run included) runs through the normal
pipeline; the contract and bundle comparisons are the ones `dpf sync --check` makes.
This module only groups those results into a few plain-language items, decides which item blocks
which, and picks the one next action.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dpf import style
from dpf.codegen import bundle_dir, bundle_problems
from dpf.contract_sync import sync_contract
from dpf.errors import FactoryError
from dpf.findings import Finding, GateKind, GateResult, Severity, Status
from dpf.pipeline import PipelineRun, run_pipeline
from dpf.project import Product, Project
from dpf.scaffold import PLACEHOLDER_MARKER
from dpf.sql.analysis import ProjectAnalysis

DONE, OPEN, BLOCKED, STUB, NA = "done", "open", "blocked", "stub", "na"

MAX_SHOWN = 3
EVERYTHING_RUN = (
    "Done means the static checks and the DuckDB fixture run passed. Nothing has run on Trino."
)

TITLES = {
    "sql_written": "SQL written",
    "contract_in_sync": "Contract in sync",
    "lint_clean": "Lint clean",
    "docs_complete": "Docs complete",
    "pii_classified": "PII classified",
    "sla_monitors": "SLA and monitors",
    "custom_rules": "Custom rules",
    "tests_pass": "Tests pass",
    "snapshots_match": "Snapshots match",
    "bundle_current": "Bundle up to date",
    "agent_review": "Agent review",
}
_GROUP = {
    "sql.lint": "lint_clean",
    "sql.fluff": "lint_clean",
    "grain.proof": "lint_clean",
    "contract.schema": "lint_clean",
    "contract.consumers": "lint_clean",
    "docs.coverage": "docs_complete",
    "docs.examples": "docs_complete",
    "lineage.policy": "pii_classified",
    "sla.budget": "sla_monitors",
    "codegen.verify": "bundle_current",
}
# Gates of these kinds, from any plugin, are one item each.
_KINDS = {GateKind.RUNTIME: "tests_pass", GateKind.AGENTIC: "agent_review"}
# A failure here means the SQL or contract can't be trusted, so later items can't run on it.
_HARD = {"sql.lint", "contract.schema"}


@dataclass
class Item:
    id: str
    status: str
    detail: str = ""
    blocked_by: str | None = None
    findings: list[Finding] = field(default_factory=list)
    next: str | None = None
    more: str | None = None  # the command that shows every finding

    @property
    def title(self) -> str:
        return TITLES[self.id]

    @property
    def counted(self) -> bool:
        return self.status in {DONE, OPEN, BLOCKED}

    @property
    def blocking(self) -> list[Finding]:
        return [f for f in self.findings if f.severity is Severity.ERROR]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity is Severity.WARNING]

    def counts(self) -> str:
        parts = []
        for count, noun in ((len(self.blocking), "error"), (len(self.warnings), "warning")):
            if count:
                parts.append(f"{count} {noun}{'s' if count != 1 else ''}")
        return ", ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "detail": self.detail,
            "blocked_by": self.blocked_by,
            "next": self.next,
            "errors": len(self.blocking),
            "warnings": len(self.warnings),
            "findings": [f.model_dump(mode="json") for f in self.findings],
        }


@dataclass
class ProductChecklist:
    product: str
    items: list[Item]

    @property
    def counted(self) -> list[Item]:
        return [i for i in self.items if i.counted]

    @property
    def done(self) -> int:
        return sum(1 for i in self.counted if i.status == DONE)

    @property
    def complete(self) -> bool:
        return self.done == len(self.counted)

    @property
    def next(self) -> str | None:
        first = next((i for i in self.items if i.status == OPEN), None)
        return first.next if first else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "product": self.product,
            "complete": self.complete,
            "done": self.done,
            "total": len(self.counted),
            "next": self.next,
            "items": [i.to_dict() for i in self.items],
        }


@dataclass
class Checklist:
    products: list[ProductChecklist]
    load_findings: list[Finding] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return not self.load_findings and all(p.complete for p in self.products)

    @property
    def exit_code(self) -> int:
        return 0 if self.complete else 1

    @property
    def next(self) -> str | None:
        if self.load_findings:
            first = self.load_findings[0]
            where = f" in {first.file}" if first.file else ""
            return f"fix {first.rule}{where}: {first.message}"
        return next((p.next for p in self.products if p.next), None)

    @property
    def stub_review(self) -> bool:
        return any(i.status == STUB for p in self.products for i in p.items)

    def to_dict(self) -> dict[str, Any]:
        return {
            "complete": self.complete,
            "exit_code": self.exit_code,
            "next": self.next,
            "load_findings": [f.model_dump(mode="json") for f in self.load_findings],
            "products": [p.to_dict() for p in self.products],
        }


# --- Building ---------------------------------------------------------------------------------


def _explain(project: Project, finding: Finding) -> Finding:
    """Every finding shows a fix: its own hint, else the rule's documented fix."""
    if finding.hint:
        return finding
    doc = project.registry.rule_docs.get(finding.rule)
    return finding.model_copy(update={"hint": doc.fix}) if doc and doc.fix else finding


def _rank(finding: Finding) -> int:
    return 0 if finding.severity is Severity.ERROR else 1


def _location(finding: Finding) -> str | None:
    if not finding.file or finding.file.startswith("<"):
        return None
    return f"{finding.file}:{finding.line}" if finding.line else finding.file


def _edit(finding: Finding) -> str:
    """The action for one finding: its fix hint, or the file to edit, tagged with the rule."""
    where = _location(finding)
    tag = f"{finding.rule}, {where}" if where else finding.rule
    if finding.hint:
        return f"{finding.hint} ({tag})"
    if where:
        return f"edit {where}: {finding.message} ({finding.rule})"
    return f"resolve {finding.rule}: {finding.message}"


def _gate_item(project: Project, item_id: str, results: list[GateResult], more: str | None) -> Item:
    """One item from the gate results grouped under it."""
    if not results:
        return Item(item_id, NA, "no gate configured")
    findings = sorted(
        (
            _explain(project, f)
            for r in results
            if r.status is not Status.BLOCKED
            for f in r.findings
            if f.severity is not Severity.INFO
        ),
        key=_rank,
    )
    statuses = {r.status for r in results}
    item = Item(item_id, DONE, findings=findings, more=more)
    if statuses & {Status.FAILED, Status.ERRORED}:
        item.status = OPEN
    elif Status.BLOCKED in statuses:
        item.status = BLOCKED
    elif Status.SKIPPED in statuses:
        skipped = ", ".join(r.gate_id for r in results if r.status is Status.SKIPPED)
        item.status, item.detail = OPEN, f"{skipped} did not run, so nothing was checked"
    if item.status == OPEN:
        item.detail = item.detail or item.counts()
        first = item.blocking[0] if item.blocking else None
        item.next = _edit(first) if first else f"resolve {item_id}: run `dpf lint`"
    elif item.status == DONE:
        item.detail = item.counts()
    return item


def _has_code(sql: str) -> bool:
    text = re.sub(r"/\*.*?\*/", "", sql, flags=re.S)
    return any(line.strip() and not line.strip().startswith("--") for line in text.splitlines())


def _sql_item(product: Product) -> Item:
    if not product.models:
        return Item(
            "sql_written",
            OPEN,
            "no models yet",
            next=f"write {product.rel_dir}/models/{product.name}.sql",
        )
    unfinished = [
        m for m in product.models.values() if PLACEHOLDER_MARKER in m.sql or not _has_code(m.sql)
    ]
    if unfinished:
        model = unfinished[0]
        return Item(
            "sql_written",
            OPEN,
            f"placeholder still in {model.path}",
            next=f"edit {model.path}: replace the placeholder query with the real one",
        )
    count = len(product.models)
    return Item("sql_written", DONE, f"{count} model{'s' if count != 1 else ''}")


def _fluff_fixable(project: Project, product: Product, findings: list[Finding]) -> bool:
    """True when `dpf lint --fix` would change a file that has a style finding."""
    try:
        from dpf.plugins.builtin.fluff import FluffConfig, build_config, fix_sql

        config = build_config(project.root, FluffConfig())
        paths = {f.file for f in findings if f.rule.startswith("FLUFF.")}
        return any(
            fix_sql(config, m.sql, m.path) != m.sql
            for m in product.models.values()
            if m.path in paths
        )
    except Exception:  # fixability is a convenience; never let it hide the findings
        return False


def _lint_next(project: Project, product: Product, item: Item) -> None:
    """Real findings first. When only style is left, autofix is one command."""
    blocking = item.blocking
    real = next((f for f in blocking if not f.rule.startswith("FLUFF.")), None)
    if real is not None:
        item.next = _edit(real)
    elif blocking and _fluff_fixable(project, product, blocking):
        item.next = f"dpf lint {product.name} --fix"


def _crash(what: str, exc: Exception) -> Finding:
    return Finding(
        rule="GATE000",
        severity=Severity.ERROR,
        message=f"{what} crashed: {type(exc).__name__}: {exc}",
        hint="This says nothing about the product. Fix the cause, then run `dpf done` again.",
    )


def _contract_item(
    project: Project, analysis: ProjectAnalysis, product: Product, sql_broken: bool
) -> Item:
    contract = f"{product.rel_dir}/contract.yaml"
    if sql_broken:
        return Item("contract_in_sync", BLOCKED, blocked_by="lint_clean")
    if not product.contract.outputs:
        return Item(
            "contract_in_sync",
            OPEN,
            "no outputs declared",
            next=f"edit {contract}: add an entry under `outputs:` for a model, then `dpf sync`",
        )
    try:
        text = sync_contract(project, analysis, product.name)
    except FactoryError as exc:
        return Item("contract_in_sync", OPEN, str(exc), next=str(exc))
    except Exception as exc:
        crash = _crash("The contract check", exc)
        return Item("contract_in_sync", OPEN, crash.message, findings=[crash], next=crash.message)
    import yaml

    if yaml.safe_load((product.directory / "contract.yaml").read_text()) != yaml.safe_load(text):
        return Item(
            "contract_in_sync",
            OPEN,
            "contract.yaml differs from the SQL",
            next=f"dpf sync {product.name}",
        )
    outputs = sorted(product.contract.outputs)
    hidden = sorted(set(product.models) - set(outputs))
    detail = f"outputs: {', '.join(outputs)}"
    if hidden:
        detail += f"; not published: {', '.join(hidden)} (add to `outputs:` in contract.yaml)"
    return Item("contract_in_sync", DONE, detail)


def _is_snap(finding: Finding) -> bool:
    return finding.rule.startswith("SNAP")


def _tests_item(project: Project, product: Product, results: list[GateResult]) -> Item:
    """The DuckDB fixture run: the runtime gate's result, minus snapshot findings."""
    more = f"dpf test {product.name}"
    if not results:
        return Item("tests_pass", NA, "no runtime gate")
    findings = sorted(
        (
            _explain(project, f)
            for r in results
            if r.status is not Status.BLOCKED
            for f in r.findings
            if not _is_snap(f)
        ),
        key=_rank,
    )
    item = Item("tests_pass", DONE, findings=findings, more=more)
    clean = all(
        r.status in (Status.PASSED, Status.FAILED) and r.metrics.get("published") for r in results
    )
    if clean and not item.blocking:
        checks = sum(r.metrics.get("checks_run", 0) for r in results)
        item.detail = f"{checks} checks passed on fixtures" + (
            f"; {item.counts()}" if item.counts() else ""
        )
        return item
    item.status = OPEN
    first = item.blocking[0] if item.blocking else None
    if any(r.status is Status.ERRORED for r in results):
        item.detail, item.next = "the run crashed", more
    elif first is not None and first.rule == "RUNTIME001":
        item.detail, item.next = "duckdb is not installed", "uv sync --extra runtime"
    else:
        item.detail = item.counts() or "the run did not publish"
        item.next = _tests_next(project, first, product.name) if first else more
    return item


def _snapshots_item(project: Project, product: Product, results: list[GateResult]) -> Item:
    """The same run's snapshot comparison (SNAP rules)."""
    findings = sorted(
        (_explain(project, f) for r in results for f in r.findings if _is_snap(f)), key=_rank
    )
    item = Item("snapshots_match", DONE, findings=findings, more=f"dpf test {product.name}")
    if not findings:
        outputs = len(product.contract.outputs)
        item.detail = f"{outputs} output{'s' if outputs != 1 else ''} match their snapshots"
        return item
    item.status, item.detail = OPEN, item.counts()
    item.next = f"dpf test --update-snapshots, then review {product.rel_dir}/snapshots/*.csv"
    return item


def _tests_next(project: Project, finding: Finding, name: str) -> str:
    if finding.rule == "RUNTIME001":
        return "uv sync --extra runtime"
    if finding.rule == "RUNTIME002" and (match := re.search(r"expected (\S+)", finding.message)):
        source = re.search(r"source (\S+):", finding.message)
        table = project.source_table(source[1]) if source else None
        header = f" with the header {','.join(c.name for c in table.columns)}" if table else ""
        return f"add {match[1]}{header}, with a small sample of dev as rows"
    return f"dpf test {name}  ({finding.rule}: {finding.message})"


def _checklist_for(
    project: Project,
    run: PipelineRun,
    name: str,
    bundles: dict[str, list[str] | Exception],
) -> ProductChecklist:
    product = project.products[name]
    grouped: dict[str, list[GateResult]] = {}
    for result in run.for_product(name):
        item_id = _KINDS.get(result.kind) or _GROUP.get(result.gate_id, "custom_rules")
        grouped.setdefault(item_id, []).append(result)
    lint_more = f"dpf lint {name}"
    items: dict[str, Item] = {"sql_written": _sql_item(product)}
    lint_results = grouped.get("lint_clean", [])
    broken = {Status.FAILED, Status.ERRORED, Status.BLOCKED}
    sql_broken = any(r.gate_id == "sql.lint" and r.status in broken for r in lint_results)
    hard = sql_broken or any(r.gate_id in _HARD and r.status in broken for r in lint_results)
    for item_id in (
        "lint_clean",
        "docs_complete",
        "pii_classified",
        "sla_monitors",
        "bundle_current",
    ):
        items[item_id] = _gate_item(project, item_id, grouped.get(item_id, []), lint_more)
    custom = grouped.get("custom_rules", [])
    items["custom_rules"] = _gate_item(project, "custom_rules", custom, lint_more)
    _lint_next(project, product, items["lint_clean"])

    analysis = ProjectAnalysis(project)
    if items["sql_written"].status == OPEN:
        for item_id in (
            "contract_in_sync",
            "lint_clean",
            "pii_classified",
            "tests_pass",
            "snapshots_match",
            "bundle_current",
        ):
            items[item_id] = Item(item_id, BLOCKED, blocked_by="sql_written")
    else:
        items["contract_in_sync"] = _contract_item(project, analysis, product, sql_broken)
        upstream = [items["sql_written"], items["contract_in_sync"]]
        stuck = next((i for i in upstream if i.status != DONE), None)
        if stuck is None and hard:
            stuck = items["lint_clean"]
        if stuck is not None:
            items["tests_pass"] = Item("tests_pass", BLOCKED, blocked_by=_root(stuck))
        else:
            items["tests_pass"] = _tests_item(project, product, grouped.get("tests_pass", []))
        tests = items["tests_pass"]
        if tests.status == DONE:
            runtime = grouped.get("tests_pass", [])
            items["snapshots_match"] = _snapshots_item(project, product, runtime)
        elif tests.status != NA:
            items["snapshots_match"] = Item(
                "snapshots_match",
                BLOCKED,
                blocked_by=_root(tests) if tests.status == BLOCKED else "tests_pass",
            )
        items["bundle_current"] = _bundle_item(
            product, bundles[name], items["bundle_current"], stuck
        )
    review = grouped.get("agent_review", [])
    items["agent_review"] = _review_item(project, review)
    if not custom:
        items.pop("custom_rules")
    ordered = [items[i] for i in TITLES if i in items]
    _finish(ordered)
    return ProductChecklist(name, ordered)


def _root(item: Item) -> str:
    """The item that really holds things up: a blocked item points at its own blocker."""
    return item.blocked_by if item.status == BLOCKED and item.blocked_by else item.id


def _bundle_item(
    product: Product,
    state: list[str] | Exception,
    gates: Item,
    stuck: Item | None,
) -> Item:
    """The generated-bundle gate, plus whether target/ matches what `dpf sync` would write."""
    if stuck is not None:
        return Item("bundle_current", BLOCKED, blocked_by=_root(stuck))
    if gates.status != DONE and gates.status != NA:
        return gates
    if isinstance(state, Exception):
        crash = _crash("The bundle check", state)
        return Item(
            "bundle_current", OPEN, crash.message, findings=[crash], next=f"dpf sync {product.name}"
        )
    if state:
        return Item(
            "bundle_current",
            OPEN,
            state[0],
            findings=gates.findings,
            next=f"dpf sync {product.name}",
        )
    return Item("bundle_current", DONE, gates.detail, findings=gates.findings)


def _review_item(project: Project, results: list[GateResult]) -> Item:
    """A stub review is never a pass. Only a review that errored is reported as open."""
    if not results:
        return Item("agent_review", NA, "not configured")
    errored = [r for r in results if r.status is Status.ERRORED]
    if errored:
        item = _gate_item(project, "agent_review", errored, None)
        item.status = OPEN
        return item
    return Item("agent_review", STUB, "stub, not run")


def _finish(items: list[Item]) -> None:
    """Blocked items name the earlier open item that holds them up."""
    open_ids = [i.id for i in items if i.status == OPEN]
    for item in items:
        if item.status == BLOCKED and item.blocked_by is None:
            item.blocked_by = next((o for o in open_ids if o != item.id), None)
        if item.status == BLOCKED:
            item.detail = f"blocked by {TITLES[item.blocked_by]}" if item.blocked_by else "blocked"


def _bundle_states(
    project: Project, names: list[str], env: str
) -> dict[str, list[str] | Exception]:
    """What is wrong with each bundle on disk, read before any gate can touch target/."""
    analysis = ProjectAnalysis(project)
    states: dict[str, list[str] | Exception] = {}
    for name in names:
        try:
            states[name] = bundle_problems(project, analysis, name, env)
        except Exception as exc:  # reported as an open item, never a pass
            states[name] = exc
    return states


@contextmanager
def _target_untouched(project: Project, names: list[str], env: str) -> Iterator[None]:
    """`command` gates write the bundle for the tool to read. `dpf done` writes nothing, so put
    target/ back exactly as it was."""
    saved: dict[Path, dict[Path, bytes]] = {}
    for name in names:
        directory = bundle_dir(project, env, name)
        saved[directory] = {
            p.relative_to(directory): p.read_bytes() for p in directory.rglob("*") if p.is_file()
        }
    try:
        yield
    finally:
        for directory, files in saved.items():
            if directory.exists():
                shutil.rmtree(directory)
            for relative, content in files.items():
                (directory / relative).parent.mkdir(parents=True, exist_ok=True)
                (directory / relative).write_bytes(content)


def build_checklist(project: Project, names: list[str], env: str | None) -> Checklist:
    env_name = env or project.config.verify_environment
    if project.load_findings:
        return Checklist([], list(project.load_findings))
    bundles = _bundle_states(project, names, env_name)
    with _target_untouched(project, names, env_name):
        run = run_pipeline(project, names, env_name)
    return Checklist([_checklist_for(project, run, n, bundles) for n in names])


# --- Text -------------------------------------------------------------------------------------


def _fix_line(hint: str, indent: str) -> str:
    return f"{indent}{style.paint('fix:', 'cyan', bold=True)} {style.paint(hint, 'green')}"


def _finding_lines(item: Item, findings: list[Finding], indent: str) -> list[str]:
    lines: list[str] = []
    last_hint = None
    for finding in findings[:MAX_SHOWN]:
        where = _location(finding) or finding.file or ""
        code = style.rule(finding.rule, finding.severity)
        head = f"{style.bold(where)} {code}" if where else code
        lines.append(f"{indent}{head}  {finding.message}")
        if finding.hint and finding.hint != last_hint:
            lines.append(_fix_line(finding.hint, f"{indent}  "))
            last_hint = finding.hint
    extra = len(findings) - MAX_SHOWN
    if extra > 0:
        see = f"; run `{item.more}`" if item.more else ""
        lines.append(style.paint(f"{indent}+{extra} more{see}", "cyan", dim=True))
    return lines


def _mark(item: Item) -> str:
    if item.status == DONE:
        return style.good("[x]")
    if item.status == OPEN:
        return style.bad("[ ]") if item.blocking else style.warn("[ ]")
    if item.status == BLOCKED:
        return style.paint("[ ]", dim=True)
    return style.paint("[-]", dim=True)


def render(checklist: Checklist) -> str:
    lines: list[str] = []
    for finding in checklist.load_findings:
        where = f"{style.bold(finding.file)}: " if finding.file else ""
        lines.append(f"{where}{style.rule(finding.rule, finding.severity)} {finding.message}")
        if finding.hint:
            lines.append(_fix_line(finding.hint, "  "))
    for product in checklist.products:
        if lines:
            lines.append("")
        if product.complete:
            lines.append(f"{style.bold(product.product)}: {style.good('done')}")
        else:
            progress = f"{product.done} of {len(product.counted)} done"
            lines.append(f"{style.bold(product.product)}: {progress}")
            lines.append("")
        for item in product.items:
            shown = item.findings if item.status == OPEN else item.warnings
            if product.complete and not shown:
                continue
            if product.complete:
                lines.append(f"  {item.title}: {item.counts()}")
                lines.extend(_finding_lines(item, shown, "      "))
                continue
            detail = item.detail if item.status != OPEN or not shown else item.counts()
            title = item.title.ljust(19)
            if item.status == BLOCKED:
                title, detail = style.paint(title, dim=True), style.paint(detail, dim=True)
            lines.append(f"  {_mark(item)} {title} {detail}".rstrip())
            lines.extend(_finding_lines(item, shown, "        "))
    lines.append("")
    if checklist.complete:
        lines.append(
            style.good(EVERYTHING_RUN)
            + (" No agent review has run." if checklist.stub_review else "")
        )
    else:
        lines.append(f"{style.bold('Next:')} {style.bold(checklist.next or 'dpf lint')}")
    return "\n".join(lines)
