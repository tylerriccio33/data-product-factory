"""Built-ins and user plugins are the same thing: each test plugin below imports only
`dpf.plugins` (the loader rejects anything else) and does something a built-in check does,
reading the same objects the built-ins read."""

from __future__ import annotations

from pathlib import Path

from support import CI, add_model, fast, findings_of, load, result, write, yaml_edit

from dpf.pipeline import LINT_SKIPS, run_pipeline
from dpf.plugins.builtin import BUILTINS, PUBLIC_ONLY
from dpf.plugins.registry import forbidden_imports

BUILTIN_DIR = Path(__file__).resolve().parent.parent / "src" / "dpf" / "plugins" / "builtin"


def _install(root: Path, name: str, source: str) -> None:
    write(root, f"plugins/{name}.py", source)
    yaml_edit(root, "factory.yaml", lambda d: d["plugins"].append({"path": f"plugins/{name}.py"}))


def test_the_public_only_builtins_would_load_as_user_plugins() -> None:
    assert set(BUILTINS) >= PUBLIC_ONLY
    for name in sorted(PUBLIC_ONLY):
        assert forbidden_imports((BUILTIN_DIR / f"{name}.py").read_text()) == []


def test_every_builtin_module_is_listed() -> None:
    modules = {p.stem for p in BUILTIN_DIR.glob("*.py") if p.stem != "__init__"}
    assert modules == set(BUILTINS)


# --- The plan and the bundle ---------------------------------------------------------------------

PLAN_PLUGIN = """
from dpf.plugins import GateContext, GateOutcome, Gate, Registry
DPF_API_VERSION = 2

class PlanGate(Gate):
    id = "par.plan"
    def run(self, ctx: GateContext):
        plan = ctx.compiled()
        return GateOutcome(findings=[], metrics={
            "models": [m.name for m in plan.models],
            "logical_names_left": [m.name for m in plan.models if "source." in m.select_sql],
            "published": plan.naming.published(ctx.product.name, "x"),
            "checks": len(plan.checks),
            "bundle_files": sorted(ctx.bundle()),
        })

def register(registry: Registry, options: dict) -> None:
    registry.add_gate(PlanGate)
"""


def test_a_plugin_reads_the_compiled_plan_and_the_bundle(root: Path) -> None:
    _install(root, "plan", PLAN_PLUGIN)
    metrics = result(fast(root), "customer_intel", "par.plan").metrics
    assert metrics["logical_names_left"] == []
    assert "account_rollup" in metrics["models"]
    assert "prd_customer_intel" in metrics["published"]
    assert metrics["checks"] > 0
    assert {"01_setup.sql", "manifest.json", "catalog.json"} <= set(metrics["bundle_files"])


# --- Sources and the dependency graph ------------------------------------------------------------

SOURCES_PLUGIN = """
from dpf.plugins import GateContext, GateOutcome, Gate, Registry
DPF_API_VERSION = 2

class SourcesGate(Gate):
    id = "par.sources"
    def run(self, ctx: GateContext):
        p = ctx.project
        return GateOutcome(findings=[], metrics={
            "tables": sorted(f"{c}.{t}" for c, cat in p.catalogs.items() for t in cat.tables),
            "consumers": p.consumers(ctx.product.name),
            "closure": p.closure(ctx.product.name),
            "resolved": all(p.source_table(s) for s in ctx.product.spec.consumes.sources),
        })

def register(registry: Registry, options: dict) -> None:
    registry.add_gate(SourcesGate)
"""


def test_a_plugin_reads_all_sources_and_the_dependency_graph(root: Path) -> None:
    _install(root, "sources", SOURCES_PLUGIN)
    project = load(root)
    run = run_pipeline(project, skip_kinds=LINT_SKIPS)
    metrics = result(run, "customer_intel", "par.sources").metrics
    assert metrics["tables"] == sorted(
        f"{c}.{t}" for c, cat in project.catalogs.items() for t in cat.tables
    )
    assert metrics["consumers"] == ["attrition_signals"]
    assert metrics["resolved"] is True
    assert result(run, "attrition_signals", "par.sources").metrics["closure"] == ["customer_intel"]


# --- Lint rules and artifacts --------------------------------------------------------------------

ARTIFACT_PLUGIN = """
from dpf.plugins import ArtifactContext, Registry
DPF_API_VERSION = 2

def artifact(ctx: ArtifactContext):
    return {"seen.txt": f"{ctx.compiled.naming.published(ctx.product.name)} {ctx.env}\\n"}

def register(registry: Registry, options: dict) -> None:
    registry.add_artifact("seen", artifact)
"""


def test_a_registered_artifact_is_in_every_bundle(root: Path) -> None:
    from dpf.codegen import compile_product, render_bundle
    from dpf.sql.analysis import ProjectAnalysis

    _install(root, "seen", ARTIFACT_PLUGIN)
    project = load(root)
    analysis = ProjectAnalysis(project)
    files = render_bundle(
        project, analysis, compile_product(project, analysis, "customer_intel", "ci")
    )
    assert "prd_customer_intel" in files["seen.txt"]
    assert files["seen.txt"].endswith(" ci\n")


PORTED = """
from sqlglot import exp
from dpf.plugins import LintContext, Registry, RuleDoc

DPF_API_VERSION = 2

def null_comparison(ctx: LintContext):
    assert ctx.model.ast is not None
    for node in ctx.model.ast.find_all(exp.EQ, exp.NEQ):
        if isinstance(node.left, exp.Null) or isinstance(node.right, exp.Null):
            yield ctx.finding(
                "PORT005", f"{node.sql(dialect='trino')} is never true (in model {ctx.model.name})",
                node=node, hint="Use IS NULL or IS NOT NULL.")

def register(registry: Registry, options: dict) -> None:
    registry.add_lint_rule("port.null_comparison", null_comparison, RuleDoc("PORT005", "null"))
"""


def test_a_lint_rule_ported_to_a_plugin_gives_the_same_findings_as_the_builtin(root: Path) -> None:
    _install(root, "ported", PORTED)
    add_model(root, CI, "nulls", "SELECT 1 AS a\nFROM stg_cases\nWHERE case_id = NULL\n")
    run = fast(root)

    def key(f) -> tuple:
        return (f.file, f.line, f.message, f.hint)

    expected = sorted(map(key, findings_of(run, "SEM005")))
    assert expected
    assert sorted(map(key, findings_of(run, "PORT005"))) == expected
