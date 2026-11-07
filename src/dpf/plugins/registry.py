"""Plugin discovery and registration, with explicit conflict and compatibility handling."""

from __future__ import annotations

import ast
import copy
import importlib
import importlib.metadata
import importlib.util
import inspect
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, Literal, overload

from pydantic import BaseModel

from dpf.errors import PluginError
from dpf.findings import Finding, GateResult, Severity
from dpf.hashing import digest, hash_file
from dpf.plugins.api import (
    API_VERSION,
    ArtifactGenerator,
    Gate,
    LintRule,
    PipelineEvent,
    Reporter,
    RuleDoc,
)
from dpf.plugins.views import RunSummary

if TYPE_CHECKING:
    from dpf.catalog.base import CatalogAdapter
    from dpf.models import FactoryConfig
    from dpf.review import Rubric

ENTRY_POINT_GROUP = "dpf.plugins"


@dataclass
class Registered[T]:
    value: T
    plugin: str


@dataclass
class Registry:
    gates: dict[str, Registered[type[Gate]]] = field(default_factory=dict)
    lint_rules: dict[str, Registered[Callable[[Any], Iterable[Finding]]]] = field(
        default_factory=dict
    )
    rule_docs: dict[str, RuleDoc] = field(default_factory=dict)
    rule_doc_owners: dict[str, str] = field(default_factory=dict)
    catalog_adapters: dict[str, Registered[CatalogAdapter]] = field(default_factory=dict)
    reporters: dict[str, Registered[Reporter]] = field(default_factory=dict)
    artifacts: dict[str, Registered[Callable[[Any], dict[str, str]]]] = field(default_factory=dict)
    rubrics: dict[str, Registered[Rubric]] = field(default_factory=dict)
    hooks: list[Registered[tuple[PipelineEvent, Callable[[Any], None]]]] = field(
        default_factory=list
    )
    # Plugin name -> content identity, mixed into every fingerprint.
    plugin_identities: dict[str, str] = field(default_factory=dict)
    current_plugin: str = "builtin"
    allow_override: bool = False

    def _fail(self, message: str) -> PluginError:
        return PluginError(f"Plugin {self.current_plugin!r}: {message}")

    def _add[T](self, table: dict[str, Registered[T]], kind: str, key: str, value: T) -> None:
        if not isinstance(key, str) or not key:
            raise self._fail(f"a {kind} needs a non-empty string name, got {key!r}")
        existing = table.get(key)
        if existing is not None and not self.allow_override:
            raise PluginError(
                f"Plugin {self.current_plugin!r} registers {kind} {key!r}, already registered by "
                f"{existing.plugin!r}. Rename it, or set `override: true` on the plugin in "
                "factory.yaml to replace it deliberately."
            )
        table[key] = Registered(value, self.current_plugin)

    def _require_callable(self, kind: str, key: str, value: object) -> None:
        if not callable(value):
            raise self._fail(f"{kind} {key!r} must be callable, got {type(value).__name__}")

    # --- The registration API, used by plugins ---------------------------------------------

    def add_gate(self, gate: type[Gate]) -> None:
        if not (inspect.isclass(gate) and issubclass(gate, Gate)):
            raise self._fail(f"add_gate needs a subclass of Gate, got {gate!r}")
        gate_id = getattr(gate, "id", None)
        if not isinstance(gate_id, str) or not gate_id:
            raise self._fail(f"gate {gate.__name__} must define a class-level string id")
        if inspect.isabstract(gate):
            missing = ", ".join(sorted(gate.__abstractmethods__))
            raise self._fail(f"gate {gate_id!r} does not implement {missing}")
        config = getattr(gate, "Config", None)
        if not (inspect.isclass(config) and issubclass(config, BaseModel)):
            raise self._fail(f"gate {gate_id!r} Config must be a pydantic BaseModel subclass")
        self._add(self.gates, "gate", gate_id, gate)

    def add_lint_rule(
        self, rule_id: str, rule: Callable[[Any], Iterable[Finding]], doc: RuleDoc | None = None
    ) -> None:
        self._require_callable("lint rule", rule_id, rule)
        self._add(self.lint_rules, "lint rule", rule_id, rule)
        if doc:
            self.add_rule_doc(doc)

    def add_rule_doc(self, doc: RuleDoc) -> None:
        if not isinstance(doc, RuleDoc) or not doc.id:
            raise self._fail(f"add_rule_doc needs a RuleDoc with an id, got {doc!r}")
        owner = self.rule_doc_owners.get(doc.id)
        if owner is not None and not self.allow_override:
            raise PluginError(
                f"Plugin {self.current_plugin!r} documents rule {doc.id!r}, already documented by "
                f"{owner!r}. Pick another rule id, or set `override: true` on the plugin in "
                "factory.yaml to replace the documentation deliberately."
            )
        self.rule_docs[doc.id] = doc
        self.rule_doc_owners[doc.id] = self.current_plugin

    def add_catalog_adapter(self, name: str, adapter: CatalogAdapter) -> None:
        self._require_callable("catalog adapter", name, adapter)
        self._add(self.catalog_adapters, "catalog adapter", name, adapter)

    def add_reporter(self, name: str, reporter: Reporter) -> None:
        self._require_callable("reporter", name, reporter)
        self._add(self.reporters, "reporter", name, reporter)

    def add_artifact(self, name: str, generator: Callable[[Any], dict[str, str]]) -> None:
        self._require_callable("artifact generator", name, generator)
        self._add(self.artifacts, "artifact generator", name, generator)

    def add_rubric(self, rubric: Rubric) -> None:
        from dpf.review import Rubric as RubricModel

        if not isinstance(rubric, RubricModel):
            raise self._fail(f"add_rubric needs a Rubric, got {type(rubric).__name__}")
        self._add(self.rubrics, "rubric", rubric.id, rubric)

    def add_hook(self, event: PipelineEvent, hook: Callable[[Any], None]) -> None:
        self._require_callable("hook", getattr(hook, "__name__", "?"), hook)
        if not isinstance(event, PipelineEvent):
            raise self._fail(f"add_hook needs a PipelineEvent, got {event!r}")
        self.hooks.append(Registered((event, hook), self.current_plugin))

    # --- Lookups, used by the factory ------------------------------------------------------

    def _get[T](self, table: dict[str, Registered[T]], kind: str, key: str) -> T:
        found = table.get(key)
        if found is None:
            raise PluginError(
                f"Unknown {kind} {key!r}. Registered: {', '.join(sorted(table)) or '(none)'}"
            )
        return found.value

    def gate(self, name: str) -> type[Gate]:
        return self._get(self.gates, "gate", name)

    def catalog_adapter(self, name: str) -> CatalogAdapter:
        return self._get(self.catalog_adapters, "catalog adapter", name)

    def reporter(self, name: str) -> Reporter:
        return self._get(self.reporters, "reporter", name)

    def artifact(self, name: str) -> Callable[[Any], dict[str, str]]:
        return self._get(self.artifacts, "artifact generator", name)

    def rubric(self, name: str) -> Rubric:
        return self._get(self.rubrics, "rubric", name)

    def emit(self, event: PipelineEvent, payload: GateResult | RunSummary) -> list[Finding]:
        """Run every hook for the event on a private copy of the payload. A raising hook never
        propagates: it comes back as a HOOK001 warning for the caller to attach to the run."""
        warnings: list[Finding] = []
        for hook in self.hooks:
            wanted, function = hook.value
            if wanted is not event:
                continue
            try:
                function(copy.deepcopy(payload))
            except Exception as exc:
                warnings.append(
                    Finding(
                        rule="HOOK001",
                        severity=Severity.WARNING,
                        message=(
                            f"A {event.value} hook from plugin {hook.plugin!r} raised "
                            f"{type(exc).__name__}: {exc}"
                        ),
                        hint="Hooks cannot change results; fix or remove the hook.",
                    )
                )
        return warnings

    @property
    def identity(self) -> str:
        return digest(self.plugin_identities)


class PluginRegistry:
    """What `register(registry, options)` receives: the `add_*` methods and nothing else.

    Plugins cannot look anything up, see other plugins, or change the override rule.
    """

    __slots__ = ("_registry",)

    def __init__(self, registry: Registry) -> None:
        self._registry = registry

    def add_gate(self, gate: type[Gate]) -> None:
        self._registry.add_gate(gate)

    def add_lint_rule(self, rule_id: str, rule: LintRule, doc: RuleDoc | None = None) -> None:
        self._registry.add_lint_rule(rule_id, rule, doc)

    def add_rule_doc(self, doc: RuleDoc) -> None:
        self._registry.add_rule_doc(doc)

    def add_catalog_adapter(self, name: str, adapter: CatalogAdapter) -> None:
        self._registry.add_catalog_adapter(name, adapter)

    def add_reporter(self, name: str, reporter: Reporter) -> None:
        self._registry.add_reporter(name, reporter)

    def add_artifact(self, name: str, generator: ArtifactGenerator) -> None:
        self._registry.add_artifact(name, generator)

    def add_rubric(self, rubric: Rubric) -> None:
        self._registry.add_rubric(rubric)

    @overload
    def add_hook(
        self, event: Literal[PipelineEvent.GATE_FINISHED], hook: Callable[[GateResult], None]
    ) -> None: ...
    @overload
    def add_hook(
        self, event: Literal[PipelineEvent.PIPELINE_FINISHED], hook: Callable[[RunSummary], None]
    ) -> None: ...
    def add_hook(self, event: PipelineEvent, hook: Callable[[Any], None]) -> None:
        self._registry.add_hook(event, hook)


def _invoke(module: ModuleType, name: str, registry: Registry, options: dict[str, Any]) -> None:
    required = getattr(module, "DPF_API_VERSION", None)
    if required != API_VERSION:
        raise PluginError(
            f"Plugin {name!r} targets plugin API {required!r}, this factory provides "
            f"{API_VERSION}. Set DPF_API_VERSION = {API_VERSION} after checking compatibility."
        )
    register = getattr(module, "register", None)
    if not callable(register):
        raise PluginError(f"Plugin {name!r} must define register(registry, options)")
    registry.current_plugin = name
    try:
        register(PluginRegistry(registry), options)
    except PluginError:
        raise
    except Exception as exc:
        raise PluginError(f"Plugin {name!r} failed during register(): {exc}") from exc


def _load_file_plugin(path: Path, name: str) -> ModuleType:
    """Import a plugin file. The module is in sys.modules while it executes, which dataclasses and
    pydantic need to resolve string annotations (`from __future__ import annotations`)."""
    module_name = f"dpf_local_plugin_{path.stem}_{digest(str(path.resolve()))[:8]}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise PluginError(f"Cannot load plugin file {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        sys.modules.pop(module_name, None)
        raise PluginError(f"Plugin {name!r} failed to import: {exc}") from exc
    return module


PUBLIC_MODULE = "dpf.plugins"


def forbidden_imports(source: str) -> list[tuple[int, str]]:
    """(line, description) of every way `source` reaches the factory other than `dpf.plugins`.

    Catches `import dpf.x`, `from dpf.x import y`, `from dpf import x`, and string literals
    handed to `import_module` / `__import__`. It cannot catch code that builds a module name at
    runtime, or a helper module the plugin imports; this is a guard against accidents, not a
    sandbox.
    """
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [(node.lineno, f"import {a.name}") for a in node.names if _is_internal(a.name)]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module == "dpf":
                found.append((node.lineno, "from dpf import ..."))
            elif _is_internal(node.module):
                found.append((node.lineno, f"from {node.module} import ..."))
        elif isinstance(node, ast.Call) and node.args:
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            first = node.args[0]
            if (
                called in {"import_module", "__import__"}
                and isinstance(first, ast.Constant)
                and isinstance(first.value, str)
                and (first.value == "dpf" or _is_internal(first.value))
            ):
                found.append((node.lineno, f"{called}({first.value!r})"))
    return sorted(found)


def _is_internal(module: str) -> bool:
    return (module == "dpf" or module.startswith("dpf.")) and module != PUBLIC_MODULE


def check_plugin_imports(path: Path, name: str) -> None:
    """Refuse a plugin source file that imports factory internals."""
    try:
        bad = forbidden_imports(path.read_text())
    except SyntaxError as exc:
        raise PluginError(f"Plugin {name!r} has a syntax error: {exc}") from exc
    if bad:
        details = "; ".join(f"{path}:{line}: {what}" for line, what in bad)
        raise PluginError(
            f"Plugin {name!r} imports factory internals ({details}). "
            f"Plugins may import only `{PUBLIC_MODULE}`."
        )


def _check_module_imports(module: ModuleType, name: str) -> None:
    source = getattr(module, "__file__", None)
    if not source or not source.endswith(".py"):
        return
    path = Path(source)
    files = sorted(path.parent.rglob("*.py")) if path.name == "__init__.py" else [path]
    for file in files:
        check_plugin_imports(file, name)


def load_registry(config: FactoryConfig, root: Path) -> Registry:
    """Builtins first, then installed entry points, then plugins named in factory.yaml."""
    from dpf import __version__
    from dpf.builtin import register_builtins

    registry = Registry()
    register_builtins(registry)
    registry.plugin_identities["builtin"] = __version__

    if config.entry_points:
        for entry_point in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP):
            name = f"entry-point:{entry_point.name}"
            try:
                module = entry_point.load()
            except Exception as exc:
                raise PluginError(f"Plugin {name!r} failed to import: {exc}") from exc
            _check_module_imports(module, name)
            _invoke(module, name, registry, {})
            dist = entry_point.dist
            registry.plugin_identities[name] = dist.version if dist else "unknown"

    for plugin in config.plugins:
        registry.allow_override = plugin.override
        if plugin.path:
            path = root / plugin.path
            if not path.is_file():
                raise PluginError(f"Plugin file not found: {path}")
            name = plugin.path
            check_plugin_imports(path, name)
            module = _load_file_plugin(path, name)
            identity = hash_file(path)
        elif plugin.module:
            name = plugin.module
            try:
                module = importlib.import_module(plugin.module)
            except ImportError as exc:
                raise PluginError(f"Plugin {name!r} failed to import: {exc}") from exc
            _check_module_imports(module, name)
            source = getattr(module, "__file__", None)
            identity = hash_file(Path(source)) if source else name
        else:
            raise PluginError("Each plugin in factory.yaml needs a path or a module")
        _invoke(module, name, registry, plugin.options)
        registry.plugin_identities[name] = digest([identity, plugin.options])
    registry.allow_override = False
    return registry
