"""The base classes behind the plugin API, plus the factory's own full-access contexts.

Plugins import everything from `dpf.plugins` (and may not import this module: the loader rejects
it). `CoreGateContext`, `CoreLintContext` and `CoreArtifactContext` below are the INTERNAL
contexts that built-in gates and generators receive. Plugin code receives the frozen views in
`dpf.plugins.views` instead.

Dependency rule: this module imports from the factory core only under TYPE_CHECKING, plus the
allowlist enforced by tests/test_plugin_boundary.py (`dpf.findings`, and `dpf.codegen` lazily).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import BaseModel, ConfigDict

from dpf.findings import Finding, GateKind, GateOutcome, Severity
from dpf.plugins import views

if TYPE_CHECKING:
    from dpf.codegen import CompiledProduct
    from dpf.project import Product, Project
    from dpf.sql.analysis import ModelAnalysis, ProductAnalysis, ProjectAnalysis

API_VERSION = 1


class InputScope(StrEnum):
    """What can change a gate's answer. It decides what its evidence covers."""

    CLOSURE = "closure"  # this product, its upstream products, and their source schemas
    PROJECT = "project"  # every product, for gates that look at consumers


class EmptyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")


@dataclass
class CoreGateContext:
    project: Project
    product: Product
    analysis: ProductAnalysis
    project_analysis: ProjectAnalysis
    config: Any
    gate_id: str
    env: str

    def compiled(self) -> CompiledProduct:
        from dpf.codegen import compile_product

        return compile_product(self.project, self.project_analysis, self.product.name, self.env)

    def finding(
        self,
        rule: str,
        message: str,
        severity: Severity = Severity.ERROR,
        file: str | None = None,
        line: int | None = None,
        hint: str | None = None,
    ) -> Finding:
        return Finding(
            rule=rule, severity=severity, message=message, file=file, line=line, hint=hint
        )


class Gate(ABC):
    """One step in the pipeline. Subclass, set `id`, implement `run`, and register it."""

    id: ClassVar[str]
    summary: ClassVar[str] = ""
    kind: ClassVar[GateKind] = GateKind.DETERMINISTIC
    scope: ClassVar[InputScope] = InputScope.CLOSURE
    Config: ClassVar[type[BaseModel]] = EmptyConfig

    def extra_inputs(self, ctx: Any) -> Any:
        """Anything else this gate's answer depends on, such as files outside the product.
        Recorded in evidence, so `dpf prove` notices when it changes."""
        return None

    @abstractmethod
    def run(self, ctx: Any) -> GateOutcome | Iterable[Finding]:
        """Plugins receive a `dpf.plugins.GateContext`; built-in gates the internal one."""
        ...


@dataclass(frozen=True)
class RuleDoc:
    """Powers `dpf explain <rule>`. Every rule should tell an agent how to fix it."""

    id: str
    summary: str
    explanation: str = ""
    fix: str = ""


@dataclass
class CoreLintContext:
    project: Project
    product: Product
    analysis: ProductAnalysis
    model: ModelAnalysis


# A SQL lint rule without writing a whole gate. It runs inside the sql.lint gate, once per model.
# It must be a pure function of the context: deterministic, no I/O, no mutation of the context.
LintRule = Callable[[views.LintContext], Iterable[Finding]]


@dataclass
class CoreArtifactContext:
    project: Project
    project_analysis: ProjectAnalysis
    compiled: CompiledProduct
    options: dict[str, Any] = field(default_factory=dict)


# Returns {relative path: file content}. Must be deterministic: codegen.verify enforces it.
ArtifactGenerator = Callable[[views.ArtifactContext], dict[str, str]]

# Renders a finished run as text, selected with `--format <name>`. Pure: no I/O.
Reporter = Callable[[views.RunSummary], str]


class PipelineEvent(StrEnum):
    GATE_FINISHED = "gate_finished"
    PIPELINE_FINISHED = "pipeline_finished"
