from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest
from support import fast, findings_of, load, result, write, yaml_edit

from dpf.errors import ConfigError, PluginError
from dpf.findings import Severity, Status
from dpf.models import FactoryConfig, SourceCatalog
from dpf.pipeline import plan_pipeline, run_pipeline
from dpf.plugins import API_VERSION, Gate, GateContext
from dpf.plugins.registry import Registry, _invoke, load_registry
from dpf.sql.analysis import ProjectAnalysis


class EchoGate(Gate):
    id = "echo"

    def run(self, ctx: GateContext) -> list:
        return []


# --- The registry ------------------------------------------------------------------------------


def test_duplicate_registration_raises_a_plugin_error() -> None:
    registry = Registry()
    registry.add_gate(EchoGate)
    with pytest.raises(PluginError, match="already registered"):
        registry.add_gate(EchoGate)


def test_duplicate_registration_names_both_plugins() -> None:
    registry = Registry()
    registry.add_gate(EchoGate)
    registry.current_plugin = "second"
    with pytest.raises(PluginError, match=r"'second'.*'builtin'"):
        registry.add_gate(EchoGate)


def test_override_replaces_a_registration_deliberately() -> None:
    class Replacement(EchoGate):
        pass

    registry = Registry()
    registry.add_gate(EchoGate)
    registry.allow_override = True
    registry.current_plugin = "replacer"
    registry.add_gate(Replacement)
    assert registry.gate("echo") is Replacement
    assert registry.gates["echo"].plugin == "replacer"


def test_every_kind_of_registration_rejects_duplicates() -> None:
    registry = Registry()
    registry.add_reporter("r", lambda run: "")
    registry.add_artifact("a", lambda ctx: {})
    registry.add_lint_rule("l", lambda ctx: [])
    registry.add_catalog_adapter(
        "c", lambda name, options, root: SourceCatalog(name=name, tables={})
    )
    for add in (
        lambda: registry.add_reporter("r", lambda run: ""),
        lambda: registry.add_artifact("a", lambda ctx: {}),
        lambda: registry.add_lint_rule("l", lambda ctx: []),
    ):
        with pytest.raises(PluginError):
            add()


def test_a_gate_without_an_id_is_rejected() -> None:
    class Nameless(Gate):
        def run(self, ctx: GateContext) -> list:
            return []

    with pytest.raises(PluginError, match="class-level string id"):
        Registry().add_gate(Nameless)


def test_unknown_lookups_list_what_is_registered() -> None:
    registry = Registry()
    registry.add_gate(EchoGate)
    with pytest.raises(PluginError, match="Registered: echo"):
        registry.gate("nope")
    with pytest.raises(PluginError, match="Unknown reporter"):
        registry.reporter("nope")


def test_wrong_api_version_is_rejected() -> None:
    module = types.ModuleType("future_plugin")
    vars(module).update(DPF_API_VERSION=API_VERSION + 1)
    vars(module).update(register=lambda registry, options: None)
    with pytest.raises(PluginError, match="targets plugin API"):
        _invoke(module, "future_plugin", Registry(), {})


def test_a_missing_api_version_is_rejected() -> None:
    module = types.ModuleType("old_plugin")
    vars(module).update(register=lambda registry, options: None)
    with pytest.raises(PluginError, match="targets plugin API None"):
        _invoke(module, "old_plugin", Registry(), {})


def test_a_plugin_without_register_is_rejected() -> None:
    module = types.ModuleType("empty_plugin")
    vars(module).update(DPF_API_VERSION=API_VERSION)
    with pytest.raises(PluginError, match=r"must define register"):
        _invoke(module, "empty_plugin", Registry(), {})


def test_a_plugin_that_crashes_in_register_is_a_plugin_error() -> None:
    def explode(registry: Registry, options: dict) -> None:
        raise RuntimeError("kaboom")

    module = types.ModuleType("bad_register")
    vars(module).update(DPF_API_VERSION=API_VERSION)
    vars(module).update(register=explode)
    with pytest.raises(PluginError, match="kaboom"):
        _invoke(module, "bad_register", Registry(), {})


GOOD_PLUGIN = """
from dpf.plugins import Gate
DPF_API_VERSION = 1

class Crash(Gate):
    id = "test.crash"
    def run(self, ctx):
        raise RuntimeError("this gate is broken")

class Quiet(Gate):
    id = "test.quiet"
    def run(self, ctx):
        return []

def register(registry, options):
    registry.add_gate(Crash)
    registry.add_gate(Quiet)
"""


def _install(root: Path, name: str, source: str, **extra: object) -> None:
    write(root, f"plugins/{name}.py", source)
    yaml_edit(
        root,
        "factory.yaml",
        lambda d: d["plugins"].append({"path": f"plugins/{name}.py", **extra}),
    )


def test_a_plugin_file_with_the_wrong_api_version_fails_loading(root: Path) -> None:
    _install(root, "future", "DPF_API_VERSION = 99\ndef register(registry, options): pass\n")
    with pytest.raises(PluginError, match="targets plugin API 99"):
        load(root)


def test_a_plugin_file_colliding_with_a_builtin_needs_override(root: Path) -> None:
    clash = (
        "from dpf.plugins import Gate\nDPF_API_VERSION = 1\n"
        "class Mine(Gate):\n    id = 'sql.lint'\n    def run(self, ctx):\n        return []\n"
        "def register(registry, options):\n    registry.add_gate(Mine)\n"
    )
    _install(root, "clash", clash)
    with pytest.raises(PluginError, match="already registered"):
        load(root)


def test_override_true_in_factory_yaml_allows_the_replacement(root: Path) -> None:
    clash = (
        "from dpf.plugins import Gate\nDPF_API_VERSION = 1\n"
        "class Mine(Gate):\n    id = 'sql.lint'\n    def run(self, ctx):\n        return []\n"
        "def register(registry, options):\n    registry.add_gate(Mine)\n"
    )
    _install(root, "clash", clash, override=True)
    assert load(root).registry.gates["sql.lint"].plugin == "plugins/clash.py"


def test_a_plugin_that_fails_to_import_is_a_plugin_error(root: Path) -> None:
    _install(root, "broken", "import not_a_real_module_xyz\n")
    with pytest.raises(PluginError, match="failed to import"):
        load(root)


def test_a_plugin_entry_needs_a_path_or_module(root: Path) -> None:
    config = FactoryConfig.model_validate(
        {"name": "x", "environments": {"ci": {"catalog": "c"}}, "plugins": [{}]}
    )
    with pytest.raises(PluginError, match="path or a module"):
        load_registry(config, root)


def test_plugin_identity_changes_when_its_options_change(root: Path) -> None:
    before = load(root).registry.identity
    yaml_edit(
        root, "factory.yaml", lambda d: d["plugins"][0]["options"].update(money_suffixes=["_x"])
    )
    assert load(root).registry.identity != before


def test_a_crashing_gate_becomes_errored_and_does_not_stop_the_run(root: Path) -> None:
    _install(root, "crashers", GOOD_PLUGIN)
    yaml_edit(
        root,
        "factory.yaml",
        lambda d: d["pipeline"]["stages"][1]["gates"].extend(
            [{"uses": "test.crash"}, {"uses": "test.quiet"}]
        ),
    )
    run = fast(root)
    crash = result(run, "customer_intel", "test.crash")
    assert crash.status is Status.ERRORED
    assert [f.rule for f in crash.findings] == ["GATE000"]
    assert "this gate is broken" in crash.findings[0].message
    assert "RuntimeError" in crash.findings[0].message
    assert result(run, "customer_intel", "test.quiet").status is Status.PASSED
    assert result(run, "attrition_signals", "test.crash").status is Status.ERRORED
    assert result(run, "customer_intel", "sql.lint").status is Status.PASSED
    assert run.exit_code == 1


# --- The command gate ----------------------------------------------------------------------------

TOOL_DPF = """
import json, sys
payload = json.load(sys.stdin)
assert payload["api_version"] == 1 and payload["product"]
print(json.dumps({"findings": [{"rule": "X001", "message": "from " + payload["product"],
                                "file": payload["product_dir"] + "/product.yaml", "line": 3}],
                  "metrics": {"seen": 1}}))
"""

TOOL_SARIF = """
import json
print(json.dumps({"runs": [{"results": [
  {"ruleId": "S001", "level": "warning", "message": {"text": "careful"},
   "locations": [{"physicalLocation": {"artifactLocation": {"uri": "a.sql"},
                                        "region": {"startLine": 7}}}]},
  {"ruleId": "S002", "level": "error", "message": {"text": "broken"}},
  {"level": "note", "message": {"text": "fyi"}}]}]}))
"""


def _command(root: Path, gate_id: str, script: str, **config: object) -> None:
    write(root, f"tools/{gate_id}.py", script)
    entry = {
        "uses": "command",
        "id": gate_id,
        "with": {"run": [sys.executable, f"tools/{gate_id}.py"], **config},
    }
    yaml_edit(
        root,
        "factory.yaml",
        lambda d: d["pipeline"]["stages"][1]["gates"].append(entry),
    )


def test_command_gate_reads_the_dpf_json_protocol(root: Path) -> None:
    _command(root, "cmd_dpf", TOOL_DPF, format="dpf")
    run = fast(root, only_gates={"cmd_dpf"})
    gate = result(run, "customer_intel", "cmd_dpf")
    assert gate.status is Status.FAILED
    finding = gate.findings[0]
    assert (finding.rule, finding.message, finding.line) == ("X001", "from customer_intel", 3)
    assert finding.severity is Severity.ERROR
    assert gate.metrics == {"seen": 1}
    assert gate.kind.value == "external"


def test_command_gate_reads_sarif_levels_and_locations(root: Path) -> None:
    _command(root, "cmd_sarif", TOOL_SARIF, format="sarif")
    gate = result(fast(root, only_gates={"cmd_sarif"}), "customer_intel", "cmd_sarif")
    by_rule = {f.rule: f for f in gate.findings}
    assert by_rule["S001"].severity is Severity.WARNING
    assert (by_rule["S001"].file, by_rule["S001"].line) == ("a.sql", 7)
    assert by_rule["S002"].severity is Severity.ERROR
    assert by_rule["EXT001"].severity is Severity.INFO
    assert gate.status is Status.FAILED


def test_command_gate_exit_code_format_fails_on_nonzero(root: Path) -> None:
    _command(
        root, "cmd_fail", "import sys\nprint('lint says no')\nsys.exit(4)\n", format="exit-code"
    )
    _command(root, "cmd_ok", "pass\n", format="exit-code")
    run = fast(root, only_gates={"cmd_fail", "cmd_ok"})
    failed = result(run, "customer_intel", "cmd_fail")
    assert failed.status is Status.FAILED
    assert failed.findings[0].rule == "EXT001"
    assert "exited 4" in failed.findings[0].message
    assert "lint says no" in failed.findings[0].message
    assert result(run, "customer_intel", "cmd_ok").status is Status.PASSED


def test_command_gate_custom_rule_id(root: Path) -> None:
    _command(root, "cmd_rule", "import sys\nsys.exit(1)\n", format="exit-code", rule="CUSTOM9")
    assert findings_of(fast(root, only_gates={"cmd_rule"}), "CUSTOM9")


def test_command_gate_reports_unreadable_output_as_ext002(root: Path) -> None:
    _command(root, "cmd_junk", "print('not json')\n", format="dpf")
    assert findings_of(fast(root, only_gates={"cmd_junk"}), "EXT002")


def test_command_gate_reports_a_missing_executable_as_ext002(root: Path) -> None:
    entry = {"uses": "command", "id": "cmd_missing", "with": {"run": ["/no/such/binary"]}}
    yaml_edit(root, "factory.yaml", lambda d: d["pipeline"]["stages"][1]["gates"].append(entry))
    assert findings_of(fast(root, only_gates={"cmd_missing"}), "EXT002")


def test_command_gate_rejects_invalid_findings_as_ext002(root: Path) -> None:
    _command(
        root,
        "cmd_invalid",
        "import json\nprint(json.dumps({'findings': [{'severity': 'catastrophic'}]}))\n",
    )
    assert findings_of(fast(root, only_gates={"cmd_invalid"}), "EXT002")


# --- Gate config validation -----------------------------------------------------------


def test_invalid_with_config_is_a_config_error(root: Path) -> None:
    yaml_edit(
        root,
        "factory.yaml",
        lambda d: d["pipeline"]["stages"][0]["gates"][3]["with"].update(bogus_option=1),
    )
    with pytest.raises(ConfigError, match="invalid `with` config"):
        plan_pipeline(load(root), "fast")


def test_invalid_command_format_is_a_config_error(root: Path) -> None:
    entry = {"uses": "command", "id": "c", "with": {"run": ["true"], "format": "xml"}}
    yaml_edit(root, "factory.yaml", lambda d: d["pipeline"]["stages"][1]["gates"].append(entry))
    with pytest.raises(ConfigError, match="invalid `with` config"):
        run_pipeline(load(root), profile="fast")


def test_missing_required_config_is_a_config_error(root: Path) -> None:
    yaml_edit(
        root,
        "factory.yaml",
        lambda d: d["pipeline"]["stages"][1]["gates"].append({"uses": "command", "id": "c"}),
    )
    with pytest.raises(ConfigError, match="invalid `with` config"):
        plan_pipeline(load(root), "fast")


def test_duplicate_gate_ids_and_forward_needs_are_config_errors(root: Path) -> None:
    yaml_edit(
        root,
        "factory.yaml",
        lambda d: d["pipeline"]["stages"][0]["gates"].append({"uses": "sla.budget"}),
    )
    with pytest.raises(ConfigError, match="Duplicate gate id"):
        plan_pipeline(load(root), "fast")


def test_needing_a_later_gate_is_a_config_error(root: Path) -> None:
    yaml_edit(
        root,
        "factory.yaml",
        lambda d: d["pipeline"]["stages"][0]["gates"][0].update(needs=["contract.schema"]),
    )
    with pytest.raises(ConfigError, match="must be an earlier gate"):
        plan_pipeline(load(root), "fast")


def test_unknown_gate_is_a_plugin_error(root: Path) -> None:
    yaml_edit(
        root,
        "factory.yaml",
        lambda d: d["pipeline"]["stages"][0]["gates"].append({"uses": "no.such.gate"}),
    )
    with pytest.raises(PluginError, match="Unknown gate"):
        plan_pipeline(load(root), "fast")


def test_a_profile_naming_an_unknown_stage_is_a_config_error(root: Path) -> None:
    yaml_edit(root, "factory.yaml", lambda d: d["pipeline"]["profiles"]["fast"].append("ghost"))
    with pytest.raises(ConfigError, match="unknown stages"):
        plan_pipeline(load(root), "fast")


# --- Loading ---------------------------------------------------------------------------------

DATACLASS_PLUGIN = """
from __future__ import annotations
from dataclasses import dataclass
from typing import ClassVar
from pydantic import BaseModel
from dpf.plugins import Gate
DPF_API_VERSION = 1

@dataclass
class Point:
    x: int
    tag: ClassVar[str] = "p"

class Model(BaseModel):
    point_count: int = 0
    names: list[str] = []

class G(Gate):
    id = "test.dc"
    def run(self, ctx):
        return []

def register(registry, options):
    assert Model(point_count=1).names == [] and Point(1).x == 1
    registry.add_gate(G)
"""


def test_a_file_plugin_may_define_dataclasses_and_models_under_future_annotations(
    root: Path,
) -> None:
    _install(root, "dc", DATACLASS_PLUGIN)
    assert "test.dc" in load(root).registry.gates


# --- Enforcement: a plugin touches only dpf.plugins ----------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "from dpf.project import Project",
        "import dpf.project",
        "from dpf import project",
        "from dpf.plugins.api import Gate",
        "import importlib; importlib.import_module('dpf.codegen')",
        "__import__('dpf.sql.analysis')",
    ],
)
def test_a_plugin_importing_factory_internals_is_rejected_with_file_and_line(
    root: Path, line: str
) -> None:
    _install(root, "sneaky", f"DPF_API_VERSION = 1\n{line}\ndef register(r, o): pass\n")
    with pytest.raises(PluginError, match=r"plugins/sneaky\.py:2.*only `dpf.plugins`"):
        load(root)


def test_a_plugin_importing_dpf_plugins_is_accepted(root: Path) -> None:
    _install(
        root,
        "fine",
        "from dpf.plugins import Gate\nDPF_API_VERSION = 1\ndef register(r, o): pass\n",
    )
    load(root)


def test_the_registry_a_plugin_receives_only_exposes_add_methods() -> None:
    seen: list[object] = []
    module = types.ModuleType("probe")
    module.DPF_API_VERSION = API_VERSION  # type: ignore[attr-defined]
    module.register = lambda registry, options: seen.append(registry)  # type: ignore[attr-defined]
    _invoke(module, "probe", Registry(), {})
    public = {n for n in dir(seen[0]) if not n.startswith("_")}
    assert public
    assert all(n.startswith("add_") for n in public)


def test_public_views_are_immutable(root: Path) -> None:
    from dataclasses import FrozenInstanceError

    from dpf.plugins.bridge import project_info

    project = load(root)
    info = project_info(project, ProjectAnalysis(project))
    product = info.product("customer_intel")
    with pytest.raises(FrozenInstanceError):
        product.name = "x"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        info.root = Path("/")  # type: ignore[misc]
    with pytest.raises(TypeError):
        product.outputs["x"] = None  # type: ignore[index]
    assert isinstance(product.tags, tuple)
    column = next(iter(product.outputs.values())).columns[0]
    with pytest.raises(FrozenInstanceError):
        column.type = "x"  # type: ignore[misc]
    model = next(iter(product.models.values()))
    assert model.ast is not model.ast, "each access is a private copy"
    model.ast.replace(None)  # type: ignore[union-attr]
    assert model.ast is not None
    report = product.pii_report()
    report.clear()
    assert product.pii_report()


def test_plugin_gates_get_the_public_context_without_internals(root: Path) -> None:
    probe = """
from dpf.plugins import Gate, Severity
DPF_API_VERSION = 1
class Probe(Gate):
    id = "test.probe"
    def run(self, ctx):
        leaks = [hasattr(ctx, "analysis"), hasattr(ctx.project, "registry")]
        if any(leaks):
            return [ctx.finding("PRB001", "internals leaked")]
        return [ctx.finding("PRB002", ctx.product.name + " " + ctx.product.version,
                            Severity.INFO)]
def register(registry, options):
    registry.add_gate(Probe)
"""
    _install(root, "probe", probe)
    yaml_edit(
        root,
        "factory.yaml",
        lambda d: d["pipeline"]["stages"][1]["gates"].append({"uses": "test.probe"}),
    )
    run = fast(root)
    assert not findings_of(run, "PRB001")
    assert findings_of(run, "PRB002")


# --- Registration is checked ---------------------------------------------------------------------


def test_add_gate_rejects_a_non_gate_and_an_abstract_gate() -> None:
    registry = Registry()
    registry.current_plugin = "p"
    with pytest.raises(PluginError, match=r"'p'.*subclass of Gate"):
        registry.add_gate(dict)  # type: ignore[arg-type]

    class NoRun(Gate):
        id = "norun"

    with pytest.raises(PluginError, match=r"'p'.*does not implement run"):
        registry.add_gate(NoRun)


def test_registering_a_non_callable_is_rejected_naming_the_plugin() -> None:
    registry = Registry()
    registry.current_plugin = "p"
    with pytest.raises(PluginError, match=r"'p'.*must be callable"):
        registry.add_reporter("r", "not a function")  # type: ignore[arg-type]
    with pytest.raises(PluginError, match=r"'p'.*must be callable"):
        registry.add_lint_rule("l", None)  # type: ignore[arg-type]


def test_a_rule_doc_cannot_silently_replace_another_without_override() -> None:
    from dpf.plugins import RuleDoc

    registry = Registry()
    registry.add_rule_doc(RuleDoc("X001", "first"))
    registry.current_plugin = "second"
    with pytest.raises(PluginError, match=r"'second'.*'builtin'"):
        registry.add_rule_doc(RuleDoc("X001", "second"))
    with pytest.raises(PluginError, match="already documented"):
        registry.add_lint_rule("new.rule", lambda ctx: [], RuleDoc("X001", "third"))
    registry.allow_override = True
    registry.add_rule_doc(RuleDoc("X001", "replaced"))
    assert registry.rule_docs["X001"].summary == "replaced"


# --- Hooks are isolated --------------------------------------------------------------------------


def test_a_raising_hook_warns_and_changes_neither_results_nor_exit_code(root: Path) -> None:
    hooks = """
from dpf.plugins import PipelineEvent
DPF_API_VERSION = 1
def boom(result):
    result.findings.clear()
    result.status = None
    raise RuntimeError("hook exploded")
def register(registry, options):
    registry.add_hook(PipelineEvent.GATE_FINISHED, boom)
    registry.add_hook(PipelineEvent.PIPELINE_FINISHED, boom)
"""
    _install(root, "hooks", hooks)
    run = fast(root)
    assert run.exit_code == 0
    assert all(r.status is Status.PASSED for r in run.results)
    assert {w.rule for w in run.warnings} == {"HOOK001"}
    message = run.warnings[0].message
    assert "hook exploded" in message
    assert "plugins/hooks.py" in message
    from dpf.plugins.bridge import run_summary
    from dpf.reporters import text_report

    assert "HOOK001" in text_report(run_summary(run))
