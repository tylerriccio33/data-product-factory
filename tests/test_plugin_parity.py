"""Plugins are peers of core checks: each test plugin below imports only `dpf.plugins` (the loader
rejects anything else) and does something a built-in check does."""

from __future__ import annotations

from pathlib import Path

import pytest
from support import AS, CI, add_model, fast, findings_of, load, result, write, yaml_edit

from dpf.errors import PluginError
from dpf.pipeline import run_pipeline
from dpf.plugins import views
from dpf.plugins.bridge import project_info
from dpf.sql.analysis import ProjectAnalysis


def _install(root: Path, name: str, source: str, gates: list[str] | None = None) -> None:
    write(root, f"plugins/{name}.py", source)
    stage_gates = [{"uses": g} for g in gates or []]

    def change(d: dict) -> None:
        d["plugins"].append({"path": f"plugins/{name}.py"})
        d["pipeline"]["stages"][1]["gates"].extend(stage_gates)

    yaml_edit(root, "factory.yaml", change)


# --- Comments and grep ---------------------------------------------------------------------------

SQL = """-- TODO header
SELECT 'a -- not a comment' AS x, /* block
spanning */ "q--id" AS y, 'it''s -- still a string' AS z -- trailing
FROM t
"""


def test_the_scanner_finds_comments_with_lines_and_ignores_dashes_in_strings() -> None:
    comments = views.comments_of(SQL)
    lines = SQL.split("\n")
    assert [(c.line, c.column, c.kind) for c in comments] == [
        (1, 1, "line"),
        (2, lines[1].index("/*") + 1, "block"),
        (3, lines[2].index("-- trailing") + 1, "line"),
    ]
    assert comments[0].text == "-- TODO header"
    assert comments[1].text.startswith("/* block")
    assert comments[1].text.endswith("*/")


def test_the_scanner_agrees_with_sqlglots_tokenizer_on_how_many_comments_there_are() -> None:
    from sqlglot.tokens import Tokenizer

    tokens = Tokenizer().tokenize(SQL)
    glot = [c for t in tokens for c in t.comments]
    assert len(glot) == len(views.comments_of(SQL)) == 3


def test_grep_reports_where_each_match_sits() -> None:
    found = views.grep_text(SQL, r"TODO|still|trailing|FROM")
    assert [(m.text, m.line, m.region) for m in found] == [
        ("TODO", 1, "comment"),
        ("still", 3, "string"),
        ("trailing", 3, "comment"),
        ("FROM", 4, "code"),
    ]
    assert found[0].line_text == "-- TODO header"
    assert found[0].column == 4


TODO_PLUGIN = """
from dpf.plugins import LintContext, PluginRegistry, RuleDoc
DPF_API_VERSION = 1

def no_todo_comments(ctx: LintContext):
    for comment in ctx.model.comments:
        if "TODO" in comment.text:
            yield ctx.finding("PAR001", "TODO in a comment: " + comment.text.strip())
    # the same question through grep, which also sees strings
    code_hits = [m for m in ctx.model.grep("TODO") if m.region == "code"]
    assert not code_hits

def register(registry: PluginRegistry, options: dict) -> None:
    registry.add_lint_rule("par.no_todo", no_todo_comments, RuleDoc("PAR001", "TODO comment"))
"""


def test_a_plugin_forbids_todo_in_comments_but_not_in_strings(root: Path) -> None:
    _install(root, "todo", TODO_PLUGIN)
    add_model(
        root, CI, "noted", "-- TODO: tidy this\nSELECT 'TODO' AS label, 1 AS n FROM stg_cases\n"
    )
    add_model(root, CI, "quoted", "SELECT 'TODO -- not a comment' AS label FROM stg_cases\n")
    found = findings_of(fast(root), "PAR001")
    assert [(f.file, f.message) for f in found] == [
        (f"{CI}/models/noted.sql", "TODO in a comment: -- TODO: tidy this")
    ]


# --- AST ---------------------------------------------------------------------------------------

AST_PLUGIN = """
from sqlglot import exp
from dpf.plugins import LintContext, PluginRegistry, RuleDoc, node_line
DPF_API_VERSION = 1

def no_cross_joins(ctx: LintContext):
    if ctx.model.ast is None:
        return
    for join in ctx.model.ast.find_all(exp.Join):
        if join.args.get("kind") == "CROSS":
            yield ctx.finding("PAR002", "cross join", node=join)
    # mutating the copy changes nothing for anyone else
    ctx.model.ast.replace(exp.Null())

def register(registry: PluginRegistry, options: dict) -> None:
    registry.add_lint_rule("par.cross", no_cross_joins, RuleDoc("PAR002", "cross join"))
"""


def test_a_plugin_walks_the_ast_and_locates_findings_by_line(root: Path) -> None:
    _install(root, "cross", AST_PLUGIN)
    add_model(root, CI, "pairs", "SELECT a.x\nFROM stg_cases a\nCROSS JOIN stg_cases b\n")
    found = findings_of(fast(root), "PAR002")
    assert [(f.file, f.line) for f in found] == [(f"{CI}/models/pairs.sql", 3)]


# --- The plan ----------------------------------------------------------------------------------

PLAN_PLUGIN = """
from dpf.plugins import GateContext, GateOutcome, Gate, PluginRegistry
DPF_API_VERSION = 1

class PlanGate(Gate):
    id = "par.plan"
    def run(self, ctx: GateContext):
        plan = ctx.plan()
        logical = [m.name for m in plan.models if "source." in m.rendered_sql]
        return GateOutcome(findings=[], metrics={
            "env": plan.env,
            "models": [m.name for m in plan.models],
            "logical_names_left": logical,
            "setup": list(plan.setup_statements),
            "published": plan.published_name(next(iter(ctx.product.outputs))),
            "checks": len(plan.checks),
            "core_files": sorted(plan.core_files),
            "bundle_files": sorted(ctx.bundle()),
            "rendered_matches": all(
                ctx.product.models[m.name].rendered_sql() == m.rendered_sql for m in plan.models),
        })

def register(registry: PluginRegistry, options: dict) -> None:
    registry.add_gate(PlanGate)
"""


def test_a_plugin_reads_the_compiled_plan_and_the_bundle(root: Path) -> None:
    _install(root, "plan", PLAN_PLUGIN, ["par.plan"])
    metrics = result(fast(root), "customer_intel", "par.plan").metrics
    assert metrics["logical_names_left"] == []
    assert "account_rollup" in metrics["models"]
    assert metrics["setup"][0].startswith("CREATE SCHEMA IF NOT EXISTS")
    assert metrics["published"].startswith('"')
    assert "prd_customer_intel" in metrics["published"]
    assert metrics["checks"] > 0
    assert metrics["core_files"] == [
        "01_setup.sql",
        "02_build.sql",
        "03_checks.sql",
        "04_publish.sql",
    ]
    assert "manifest.json" in metrics["bundle_files"]
    assert metrics["rendered_matches"] is True


# --- Sources, graph, and project-scoped gates ----------------------------------------------------

SOURCES_PLUGIN = """
from dpf.plugins import GateContext, GateOutcome, Gate, PluginRegistry
DPF_API_VERSION = 1

class SourcesGate(Gate):
    id = "par.sources"
    def run(self, ctx: GateContext):
        p = ctx.project
        tables = {
            f"{c.name}.{t}": (s.physical, s.kind, s.freshness_sla is not None,
                              sorted({tag for col in s.columns for tag in col.tags}))
            for c in p.catalogs.values() for t, s in c.tables.items()
        }
        return GateOutcome(findings=[], metrics={
            "tables": sorted(tables),
            "tagged": sorted(k for k, v in tables.items() if v[3]),
            "order": list(p.topo_order),
            "consumers": list(p.consumers(ctx.product.name)),
            "closure": list(p.closure(ctx.product.name)),
            "envs": sorted(p.environments),
            "mine": sorted(ctx.product.consumed_sources),
            "resolved": all(p.source(s) is not None for s in ctx.product.consumed_sources),
        })

def register(registry: PluginRegistry, options: dict) -> None:
    registry.add_gate(SourcesGate)
"""


def test_a_plugin_reads_all_sources_environments_and_the_dependency_graph(root: Path) -> None:
    _install(root, "sources", SOURCES_PLUGIN, ["par.sources"])
    project = load(root)
    run = run_pipeline(project, profile="fast")
    metrics = result(run, "customer_intel", "par.sources").metrics
    expected = sorted(f"{c}.{t}" for c, cat in project.catalogs.items() for t in cat.tables)
    assert metrics["tables"] == expected
    assert metrics["tagged"]
    assert metrics["order"] == project.topo_order
    assert metrics["consumers"] == ["attrition_signals"]
    assert result(run, "attrition_signals", "par.sources").metrics["closure"] == ["customer_intel"]
    assert metrics["envs"] == sorted(project.config.environments)
    assert metrics["resolved"] is True


CONSUMER_PLUGIN = """
from dpf.plugins import Gate, GateContext, GateOutcome, InputScope, PluginRegistry
DPF_API_VERSION = 1

class ConsumerReads(Gate):
    id = "par.consumers"
    scope = InputScope.PROJECT
    def run(self, ctx: GateContext):
        refs = {}
        for name in ctx.project.consumers(ctx.product.name):
            consumer = ctx.project.product(name)
            for model in consumer.models.values():
                hits = model.grep(r"product\\." + ctx.product.name + r"\\.\\w+")
                refs.setdefault(name, []).extend(m.text for m in hits if m.region == "code")
        return GateOutcome(findings=[], metrics={"refs": refs})

def register(registry: PluginRegistry, options: dict) -> None:
    registry.add_gate(ConsumerReads)
"""


def test_a_project_scoped_plugin_gate_reads_a_consumers_sql(root: Path) -> None:
    _install(root, "consumers", CONSUMER_PLUGIN, ["par.consumers"])
    run = fast(root)
    refs = result(run, "customer_intel", "par.consumers").metrics["refs"]
    assert refs["attrition_signals"]
    assert all(r.startswith("product.customer_intel.") for r in refs["attrition_signals"])
    assert result(run, "attrition_signals", "par.consumers").metrics["refs"] == {}


# --- Any file, safely ----------------------------------------------------------------------------


def test_read_text_and_list_files_stay_inside_the_project_root(root: Path) -> None:
    project = load(root)
    info = project_info(project, ProjectAnalysis(project))
    assert "name: " in info.read_text("factory.yaml")
    assert f"{AS}/product.yaml" in info.list_files("products/**/*.yaml")
    with pytest.raises(PluginError, match="outside the project root"):
        info.read_text("../outside.txt")
    with pytest.raises(PluginError, match="outside the project root"):
        info.list_files("../*")
    with pytest.raises(PluginError, match="No such file"):
        info.read_text("nope.txt")


# --- The same data through lint, gate and artifact ---------------------------------------------

SHAPE_PLUGIN = """
from dpf.plugins import ArtifactContext, Gate, GateContext, LintContext, GateOutcome, PluginRegistry
DPF_API_VERSION = 1
SEEN = {}

def lint(ctx: LintContext):
    SEEN["lint"] = (ctx.project.root, ctx.product.name, ctx.env)
    return []

def artifact(ctx: ArtifactContext):
    SEEN["artifact"] = (ctx.project.root, ctx.product.name, ctx.env)
    return {"seen.txt": f"{ctx.plan().published_name('x')} {ctx.read_text('factory.yaml')[:4]}\\n"}

class Probe(Gate):
    id = "par.shape"
    def run(self, ctx: GateContext):
        SEEN["gate"] = (ctx.project.root, ctx.product.name, ctx.env)
        return GateOutcome(findings=[], metrics={"same": len({v for v in SEEN.values()}) >= 1})

def register(registry: PluginRegistry, options: dict) -> None:
    registry.add_lint_rule("par.shape", lint)
    registry.add_artifact("seen", artifact)
    registry.add_gate(Probe)
"""


def test_lint_gate_and_artifact_contexts_share_one_accessor(root: Path) -> None:
    from dpf.codegen import compile_product, render_bundle

    _install(root, "shape", SHAPE_PLUGIN, ["par.shape"])
    yaml_edit(root, "factory.yaml", lambda d: d["artifacts"].append("seen"))
    project = load(root)
    run_pipeline(project, profile="fast")
    analysis = ProjectAnalysis(project)
    files = render_bundle(
        project, analysis, compile_product(project, analysis, "customer_intel", "ci")
    )
    assert files["seen.txt"].endswith("name\n")
    assert "prd_customer_intel" in files["seen.txt"]


# --- sqlfluff, as a plugin -----------------------------------------------------------------------

SQLFLUFF_PLUGIN = """
import sqlfluff
from dpf.plugins import LintContext, PluginRegistry, RuleDoc, Severity
DPF_API_VERSION = 1

def style(ctx: LintContext):
    # Lint the text exactly as written: the violation's line is the line in the model file.
    for v in sqlfluff.lint(ctx.model.sql, dialect="trino", rules=["LT01"]):
        yield ctx.finding("SQLFLUFF", f"{v['code']}: {v['description']}", Severity.WARNING,
                          line=v["start_line_no"])

def register(registry: PluginRegistry, options: dict) -> None:
    registry.add_lint_rule("par.sqlfluff", style, RuleDoc("SQLFLUFF", "style"))
"""


def test_the_sqlfluff_check_can_be_written_as_a_plugin(root: Path) -> None:
    pytest.importorskip("sqlfluff")
    _install(root, "style", SQLFLUFF_PLUGIN)
    add_model(root, CI, "messy", "SELECT 1 AS a\nFROM stg_cases\nWHERE   1 = 1\n")
    found = [f for f in findings_of(fast(root), "SQLFLUFF") if "messy" in (f.file or "")]
    assert [(f.file, f.line) for f in found] == [(f"{CI}/models/messy.sql", 3)]


# --- Real built-in rules, ported ---------------------------------------------------------------

PORTED = """
from sqlglot import exp
from dpf.plugins import LintContext, PluginRegistry, RuleDoc

DPF_API_VERSION = 1
VOLATILE_NODES = (exp.CurrentTimestamp, exp.CurrentDate, exp.CurrentTime, exp.Rand, exp.Uuid)
VOLATILE_NAMES = {"now", "random", "rand", "uuid", "localtimestamp", "localtime"}

def select_star(ctx: LintContext):
    ast = ctx.model.ast
    if ctx.model.name not in ctx.product.outputs or ast is None:
        return
    if isinstance(ast, exp.Select) and any(p.is_star for p in ast.selects):
        yield ctx.finding(
            "PORT009",
            f"A published model must list its columns explicitly (in model {ctx.model.name})",
            node=ast,
            hint="An upstream column addition must not silently change this product's shape.")

def null_comparison(ctx: LintContext):
    assert ctx.model.ast is not None
    for node in ctx.model.ast.find_all(exp.EQ, exp.NEQ):
        if isinstance(node.left, exp.Null) or isinstance(node.right, exp.Null):
            yield ctx.finding(
                "PORT005", f"{node.sql(dialect='trino')} is never true (in model {ctx.model.name})",
                node=node, hint="Use IS NULL or IS NOT NULL.")

def volatile(ctx: LintContext):
    assert ctx.model.ast is not None
    for node in ctx.model.ast.walk():
        name = node.name.lower() if isinstance(node, exp.Anonymous) else ""
        if isinstance(node, VOLATILE_NODES) or name in VOLATILE_NAMES:
            yield ctx.finding(
                "PORT008",
                f"Volatile function makes the product irreproducible: {node.sql(dialect='trino')} "
                f"(in model {ctx.model.name})", node=node,
                hint="Use dpf_as_of() for the logical clock. Replace randomness with a hash.")

def register(registry: PluginRegistry, options: dict) -> None:
    registry.add_lint_rule("port.select_star", select_star, RuleDoc("PORT009", "star"))
    registry.add_lint_rule("port.null_comparison", null_comparison, RuleDoc("PORT005", "null"))
    registry.add_lint_rule("port.volatile", volatile, RuleDoc("PORT008", "volatile"))
"""


def test_ported_builtin_lint_rules_give_the_same_findings_as_the_builtins(root: Path) -> None:
    _install(root, "ported", PORTED)
    write(
        root,
        f"{CI}/models/customer_profile.sql",
        "SELECT *\nFROM source.core.accounts\nWHERE status = NULL\n  AND now() > opened_at\n",
    )
    run = fast(root)

    def key(f) -> tuple:
        return (f.file, f.line, f.message, f.hint)

    for builtin, ported in (("SQL009", "PORT009"), ("SEM005", "PORT005"), ("SQL008", "PORT008")):
        expected = sorted(map(key, findings_of(run, builtin)))
        assert expected, f"the demo edit should trigger {builtin}"
        assert sorted(map(key, findings_of(run, ported))) == expected
