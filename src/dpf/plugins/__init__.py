"""The plugin contract: the one public import for plugin authors.

    from dpf.plugins import Gate, GateContext, Finding, Severity, RuleDoc

Everything in `__all__` is covered by API_VERSION. The loader rejects a plugin that imports any
other `dpf.*` module. See docs/PLUGINS.md.

Dependency direction: plugins depend on `dpf.plugins`; the factory depends on `dpf.plugins`;
`dpf.plugins` depends on the factory only for the lazy names below and for
`registry.load_registry` / `GateContext.compiled()`, both imported at call time. `Rubric`,
`Criterion` and `CatalogAdapter` live in factory modules that import this package, so they are
resolved on first access.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from dpf.errors import PluginError
from dpf.findings import Finding, GateKind, GateOutcome, GateResult, Severity, Status
from dpf.plugins.api import (
    API_VERSION,
    ArtifactGenerator,
    EmptyConfig,
    Gate,
    InputScope,
    LintRule,
    PipelineEvent,
    Reporter,
    RuleDoc,
)
from dpf.plugins.registry import PluginRegistry
from dpf.plugins.views import (
    ArtifactContext,
    CatalogInfo,
    CheckInfo,
    ColumnInfo,
    Comment,
    CustomCheckInfo,
    EnvironmentInfo,
    GateContext,
    GrainProof,
    GrepMatch,
    LintContext,
    ModelInfo,
    OutputInfo,
    PlanInfo,
    PlanModel,
    ProductInfo,
    ProjectInfo,
    RefInfo,
    RunSummary,
    SlaInfo,
    SourceColumnInfo,
    SourceInfo,
    StreamInfo,
    UseCaseInfo,
    WaiverInfo,
    node_line,
)

if TYPE_CHECKING:
    from dpf.catalog.base import CatalogAdapter
    from dpf.models import SourceCatalog, SourceColumn, SourceTable, StreamConfig
    from dpf.review import Criterion, Rubric

# Name -> module that defines it. Resolved on first access to avoid import cycles.
_LAZY = {
    "Rubric": "dpf.review",
    "Criterion": "dpf.review",
    "CatalogAdapter": "dpf.catalog.base",
    "SourceCatalog": "dpf.models",
    "SourceColumn": "dpf.models",
    "SourceTable": "dpf.models",
    "StreamConfig": "dpf.models",
}

__all__ = [
    "API_VERSION",
    "ArtifactContext",
    "ArtifactGenerator",
    "CatalogAdapter",
    "CatalogInfo",
    "CheckInfo",
    "ColumnInfo",
    "Comment",
    "Criterion",
    "CustomCheckInfo",
    "EmptyConfig",
    "EnvironmentInfo",
    "Finding",
    "Gate",
    "GateContext",
    "GateKind",
    "GateOutcome",
    "GateResult",
    "GrainProof",
    "GrepMatch",
    "InputScope",
    "LintContext",
    "LintRule",
    "ModelInfo",
    "OutputInfo",
    "PipelineEvent",
    "PlanInfo",
    "PlanModel",
    "PluginError",
    "PluginRegistry",
    "ProductInfo",
    "ProjectInfo",
    "RefInfo",
    "Reporter",
    "Rubric",
    "RuleDoc",
    "RunSummary",
    "Severity",
    "SlaInfo",
    "SourceCatalog",
    "SourceColumn",
    "SourceColumnInfo",
    "SourceInfo",
    "SourceTable",
    "Status",
    "StreamConfig",
    "StreamInfo",
    "UseCaseInfo",
    "WaiverInfo",
    "node_line",
]


def __getattr__(name: str) -> Any:
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module 'dpf.plugins' has no attribute {name!r}")
    value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value
