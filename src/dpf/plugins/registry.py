"""Plugin discovery and registration, with explicit conflict and compatibility handling."""

from __future__ import annotations

import importlib
import importlib.metadata
import importlib.util
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

from dpf.errors import PluginError
from dpf.hashing import digest, hash_file
from dpf.plugins.api import (
    API_VERSION,
    ArtifactGenerator,
    Gate,
    Hook,
    LintRule,
    PipelineEvent,
    RuleDoc,
)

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
    lint_rules: dict[str, Registered[LintRule]] = field(default_factory=dict)
    rule_docs: dict[str, RuleDoc] = field(default_factory=dict)
    catalog_adapters: dict[str, Registered[CatalogAdapter]] = field(default_factory=dict)
    reporters: dict[str, Registered[Callable[..., str]]] = field(default_factory=dict)
    artifacts: dict[str, Registered[ArtifactGenerator]] = field(default_factory=dict)
    rubrics: dict[str, Registered[Rubric]] = field(default_factory=dict)
    hooks: list[Registered[Hook]] = field(default_factory=list)
    # Plugin name -> content identity, mixed into every fingerprint.
    plugin_identities: dict[str, str] = field(default_factory=dict)
    current_plugin: str = "builtin"
    allow_override: bool = False

    def _add[T](self, table: dict[str, Registered[T]], kind: str, key: str, value: T) -> None:
        existing = table.get(key)
        if existing is not None and not self.allow_override:
            raise PluginError(
                f"Plugin {self.current_plugin!r} registers {kind} {key!r}, already registered by "
                f"{existing.plugin!r}. Rename it, or set `override: true` on the plugin in "
                "factory.yaml to replace it deliberately."
            )
        table[key] = Registered(value, self.current_plugin)

    # --- The registration API, used by plugins ---------------------------------------------

    def add_gate(self, gate: type[Gate]) -> None:
        if not getattr(gate, "id", None):
            raise PluginError(f"Gate {gate.__name__} must define a class-level id")
        self._add(self.gates, "gate", gate.id, gate)

    def add_lint_rule(self, rule_id: str, rule: LintRule, doc: RuleDoc | None = None) -> None:
        self._add(self.lint_rules, "lint rule", rule_id, rule)
        if doc:
            self.rule_docs[doc.id] = doc

    def add_rule_doc(self, doc: RuleDoc) -> None:
        self.rule_docs[doc.id] = doc

    def add_catalog_adapter(self, name: str, adapter: CatalogAdapter) -> None:
        self._add(self.catalog_adapters, "catalog adapter", name, adapter)

    def add_reporter(self, name: str, reporter: Callable[..., str]) -> None:
        self._add(self.reporters, "reporter", name, reporter)

    def add_artifact(self, name: str, generator: ArtifactGenerator) -> None:
        self._add(self.artifacts, "artifact generator", name, generator)

    def add_rubric(self, rubric: Rubric) -> None:
        self._add(self.rubrics, "rubric", rubric.id, rubric)

    def add_hook(self, hook: Hook) -> None:
        self.hooks.append(Registered(hook, self.current_plugin))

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

    def reporter(self, name: str) -> Callable[..., str]:
        return self._get(self.reporters, "reporter", name)

    def artifact(self, name: str) -> ArtifactGenerator:
        return self._get(self.artifacts, "artifact generator", name)

    def rubric(self, name: str) -> Rubric:
        return self._get(self.rubrics, "rubric", name)

    def emit(self, event: PipelineEvent, payload: Any) -> None:
        for hook in self.hooks:
            hook.value(event, payload)

    @property
    def identity(self) -> str:
        return digest(self.plugin_identities)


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
        register(registry, options)
    except PluginError:
        raise
    except Exception as exc:
        raise PluginError(f"Plugin {name!r} failed during register(): {exc}") from exc


def _load_file_plugin(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"dpf_local_plugin_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise PluginError(f"Cannot load plugin file {path}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise PluginError(f"Plugin {name!r} failed to import: {exc}") from exc
    return module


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
            module = _load_file_plugin(path, name)
            identity = hash_file(path)
        elif plugin.module:
            name = plugin.module
            try:
                module = importlib.import_module(plugin.module)
            except ImportError as exc:
                raise PluginError(f"Plugin {name!r} failed to import: {exc}") from exc
            source = getattr(module, "__file__", None)
            identity = hash_file(Path(source)) if source else name
        else:
            raise PluginError("Each plugin in factory.yaml needs a path or a module")
        _invoke(module, name, registry, plugin.options)
        registry.plugin_identities[name] = digest([identity, plugin.options])
    registry.allow_override = False
    return registry
