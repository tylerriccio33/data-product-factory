"""The plugin API: the one module a plugin may import from dpf.

    from dpf.plugins import Gate, GateContext, Finding, Severity, RuleDoc, Registry

It re-exports the factory's real types: a context holds the actual `Project`, `Product`,
analyses and compiled plan, so a plugin reads exactly what the built-in checks read. The
built-in checks are plugins too (`dpf.plugins.builtin`), registered through the same `Registry`.
Everything in `__all__` is covered by API_VERSION. The loader rejects a user plugin that imports
any other `dpf.*` module. See docs/PLUGINS.md.

The core types are resolved on first access, because the modules that define them import this
package.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from dpf.errors import PluginError
from dpf.findings import Finding, GateKind, GateOutcome, GateResult, Severity, Status
from dpf.plugins.api import (
    API_VERSION,
    ArtifactContext,
    ArtifactGenerator,
    Criterion,
    Gate,
    GateContext,
    LintContext,
    LintRule,
    PipelineEvent,
    Rubric,
    RuleDoc,
)
from dpf.plugins.registry import Registry

if TYPE_CHECKING:
    from dpf.catalog.base import CatalogAdapter
    from dpf.codegen import CompiledCheck, CompiledModel, CompiledProduct, Naming
    from dpf.models import (
        Contract,
        ContractColumn,
        ContractOutput,
        ProductSpec,
        SourceCatalog,
        SourceColumn,
        SourceTable,
        StreamConfig,
        format_duration,
    )
    from dpf.pipeline import PipelineRun
    from dpf.project import ModelFile, Product, Project
    from dpf.sql.analysis import (
        ColumnRef,
        ModelAnalysis,
        ProductAnalysis,
        ProjectAnalysis,
        Ref,
        node_line,
    )

# Name -> module that defines it.
_LAZY = {
    "CatalogAdapter": "dpf.catalog.base",
    **dict.fromkeys(("CompiledCheck", "CompiledModel", "CompiledProduct", "Naming"), "dpf.codegen"),
    **dict.fromkeys(
        (
            "Contract",
            "ContractColumn",
            "ContractOutput",
            "ProductSpec",
            "SourceCatalog",
            "SourceColumn",
            "SourceTable",
            "StreamConfig",
            "format_duration",
        ),
        "dpf.models",
    ),
    "PipelineRun": "dpf.pipeline",
    **dict.fromkeys(("ModelFile", "Product", "Project"), "dpf.project"),
    **dict.fromkeys(
        ("ColumnRef", "ModelAnalysis", "ProductAnalysis", "ProjectAnalysis", "Ref", "node_line"),
        "dpf.sql.analysis",
    ),
}

__all__ = [
    "API_VERSION",
    "ArtifactContext",
    "ArtifactGenerator",
    "CatalogAdapter",
    "ColumnRef",
    "CompiledCheck",
    "CompiledModel",
    "CompiledProduct",
    "Contract",
    "ContractColumn",
    "ContractOutput",
    "Criterion",
    "Finding",
    "Gate",
    "GateContext",
    "GateKind",
    "GateOutcome",
    "GateResult",
    "LintContext",
    "LintRule",
    "ModelAnalysis",
    "ModelFile",
    "Naming",
    "PipelineEvent",
    "PipelineRun",
    "PluginError",
    "Product",
    "ProductAnalysis",
    "ProductSpec",
    "Project",
    "ProjectAnalysis",
    "Ref",
    "Registry",
    "Rubric",
    "RuleDoc",
    "Severity",
    "SourceCatalog",
    "SourceColumn",
    "SourceTable",
    "Status",
    "StreamConfig",
    "format_duration",
    "node_line",
]


def __getattr__(name: str) -> Any:
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module 'dpf.plugins' has no attribute {name!r}")
    value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value
