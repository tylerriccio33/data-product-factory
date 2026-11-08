from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest
from support import fast, findings_of, load, result, write, yaml_edit

from dpf.errors import ConfigError, PluginError
from dpf.findings import Status
from dpf.models import FactoryConfig, SourceCatalog
from dpf.plugins import API_VERSION, Gate, GateContext
from dpf.plugins.registry import Registry, _invoke, load_registry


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
    registry.current_plugin = "builtin"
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
    assert registry.gates["echo"].value is Replacement
    assert registry.gates["echo"].plugin == "replacer"


def test_every_kind_of_registration_rejects_duplicates() -> None:
    registry = Registry()
    registry.add_artifact("a", lambda ctx: {})
    registry.add_lint_rule("l", lambda ctx: [])
    registry.add_catalog_adapter(
        "c", lambda name, options, root: SourceCatalog(name=name, tables={})
    )
    for add in (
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
    registry.add_catalog_adapter(
        "yaml", lambda name, options, root: SourceCatalog(name=name, tables={})
    )
    with pytest.raises(PluginError, match="Registered: yaml"):
        registry.catalog_adapter("nope")
    with pytest.raises(PluginError, match="Unknown rubric"):
        registry.rubric("nope")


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
DPF_API_VERSION = 2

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
        "from dpf.plugins import Gate\nDPF_API_VERSION = 2\n"
        "class Mine(Gate):\n    id = 'sql.lint'\n    def run(self, ctx):\n        return []\n"
        "def register(registry, options):\n    registry.add_gate(Mine)\n"
    )
    _install(root, "clash", clash)
    with pytest.raises(PluginError, match="already registered"):
        load(root)


def test_override_true_in_factory_yaml_allows_the_replacement(root: Path) -> None:
    clash = (
        "from dpf.plugins import Gate\nDPF_API_VERSION = 2\n"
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
    with pytest.raises(PluginError, match="needs a path, a module, or a builtin"):
        load_registry(config, root)


def test_a_crashing_gate_becomes_errored_and_does_not_stop_the_run(root: Path) -> None:
    _install(root, "crashers", GOOD_PLUGIN)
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


def _command(root: Path, gate_id: str, script: str, **config: object) -> None:
    write(root, f"tools/{gate_id}.py", script)
    run = [sys.executable, f"tools/{gate_id}.py", "{product_dir}", "{bundle_dir}"]

    def change(d: dict) -> None:
        entry = next(p for p in d["plugins"] if p.get("builtin") == "command")
        entry["options"][gate_id] = {"run": run, **config}

    yaml_edit(root, "factory.yaml", change)


def test_command_gate_fails_on_a_nonzero_exit_with_the_tools_output(root: Path) -> None:
    _command(root, "cmd_fail", "import sys\nprint('lint says no', sys.argv[1])\nsys.exit(4)\n")
    _command(root, "cmd_ok", "import pathlib, sys\nassert pathlib.Path(sys.argv[2]).is_dir()\n")
    run = fast(root, only_gates={"cmd_fail", "cmd_ok"})
    failed = result(run, "customer_intel", "cmd_fail")
    assert failed.status is Status.FAILED
    assert failed.kind.value == "external"
    assert failed.findings[0].rule == "EXT001"
    assert "exited 4" in failed.findings[0].message
    assert "lint says no products/customer_intel" in failed.findings[0].message
    assert result(run, "customer_intel", "cmd_ok").status is Status.PASSED


def test_command_gate_custom_rule_id(root: Path) -> None:
    _command(root, "cmd_rule", "import sys\nsys.exit(1)\n", rule="CUSTOM9")
    assert findings_of(fast(root, only_gates={"cmd_rule"}), "CUSTOM9")


def test_command_gate_reports_a_missing_executable_as_ext002(root: Path) -> None:
    def change(d: dict) -> None:
        entry = next(p for p in d["plugins"] if p.get("builtin") == "command")
        entry["options"]["cmd_missing"] = {"run": ["/no/such/binary"]}

    yaml_edit(root, "factory.yaml", change)
    assert findings_of(fast(root, only_gates={"cmd_missing"}), "EXT002")


# --- Built-in plugin configuration ---------------------------------------------------------------


def _builtin_options(root: Path, name: str, options: dict) -> None:
    def change(d: dict) -> None:
        d["plugins"] = [p for p in d["plugins"] if p.get("builtin") != name]
        d["plugins"].append({"builtin": name, "options": options})

    yaml_edit(root, "factory.yaml", change)


def test_invalid_builtin_options_are_a_plugin_error(root: Path) -> None:
    _builtin_options(root, "lineage", {"bogus_option": 1})
    with pytest.raises(PluginError, match=r"(?s)builtin:lineage.*bogus_option"):
        load(root)


def test_a_command_without_run_is_a_plugin_error(root: Path) -> None:
    _builtin_options(root, "command", {"c": {}})
    with pytest.raises(PluginError, match="builtin:command"):
        load(root)


def test_an_unknown_builtin_is_a_plugin_error(root: Path) -> None:
    yaml_edit(root, "factory.yaml", lambda d: d["plugins"].append({"builtin": "nope"}))
    with pytest.raises(PluginError, match="Unknown built-in plugin 'nope'"):
        load(root)


def test_a_builtin_configured_twice_is_a_plugin_error(root: Path) -> None:
    yaml_edit(root, "factory.yaml", lambda d: d["plugins"].append({"builtin": "lineage"}))
    with pytest.raises(PluginError, match="configured twice"):
        load(root)


def test_every_builtin_is_on_without_any_configuration(root: Path) -> None:
    yaml_edit(root, "factory.yaml", lambda d: d.__setitem__("plugins", []))
    plugins = {r.plugin for r in load(root).registry.gates.values()}
    assert plugins == {
        f"builtin:{n}" for n in ("sql_lint", "contract", "codegen", "lineage", "grain", "sla")
    } | {f"builtin:{n}" for n in ("docs", "fluff", "runtime")}


@pytest.mark.parametrize("key", ["pipeline", "artifacts"])
def test_a_removed_config_key_is_a_config_error_that_says_what_replaced_it(
    root: Path, key: str
) -> None:
    yaml_edit(root, "factory.yaml", lambda d: d.__setitem__(key, []))
    with pytest.raises(ConfigError, match=f"`{key}:` was removed.*builtin"):
        load(root)


def test_a_gate_may_need_only_a_gate_registered_before_it() -> None:
    class Needy(EchoGate):
        id = "needy"
        needs = ("later",)

    with pytest.raises(PluginError, match="needs 'later', which must be registered first"):
        Registry().add_gate(Needy)


# --- Loading ---------------------------------------------------------------------------------

DATACLASS_PLUGIN = """
from __future__ import annotations
from dataclasses import dataclass
from typing import ClassVar
from pydantic import BaseModel
from dpf.plugins import Gate
DPF_API_VERSION = 2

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
    _install(root, "sneaky", f"DPF_API_VERSION = 2\n{line}\ndef register(r, o): pass\n")
    with pytest.raises(PluginError, match=r"plugins/sneaky\.py:2.*only `dpf.plugins`"):
        load(root)


def test_a_plugin_importing_dpf_plugins_is_accepted(root: Path) -> None:
    _install(
        root,
        "fine",
        "from dpf.plugins import Gate\nDPF_API_VERSION = 2\ndef register(r, o): pass\n",
    )
    load(root)


def test_plugin_gates_read_the_factorys_own_objects(root: Path) -> None:
    probe = """
from dpf.plugins import Gate, GateContext, Product, Project, Severity
DPF_API_VERSION = 2
class Probe(Gate):
    id = "test.probe"
    needs = ("sql.lint",)
    def run(self, ctx: GateContext):
        assert isinstance(ctx.project, Project) and isinstance(ctx.product, Product)
        models = sorted(ctx.analysis.models)
        return [ctx.finding("PRB002", f"{ctx.product.spec.version} {models[0]}", Severity.INFO)]
def register(registry, options):
    registry.add_gate(Probe)
"""
    _install(root, "probe", probe)
    [finding] = [f for f in findings_of(fast(root), "PRB002") if "account_rollup" in f.message]
    assert finding.message.startswith("1.")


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
        registry.add_artifact("a", "not a function")  # type: ignore[arg-type]
    with pytest.raises(PluginError, match=r"'p'.*must be callable"):
        registry.add_lint_rule("l", None)  # type: ignore[arg-type]


def test_a_rule_doc_cannot_silently_replace_another_without_override() -> None:
    from dpf.plugins import RuleDoc

    registry = Registry()
    registry.current_plugin = "builtin"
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
DPF_API_VERSION = 2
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
    from dpf.report import text_report

    assert "HOOK001" in text_report(run)
