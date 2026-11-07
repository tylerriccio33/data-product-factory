"""The public plugin API. Anything importable from here is covered by API_VERSION."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import BaseModel, ConfigDict

from dpf.findings import Finding, GateKind, GateOutcome, Severity

if TYPE_CHECKING:
    from dpf.codegen import CompiledProduct
    from dpf.project import Product, Project
    from dpf.sql.analysis import ModelAnalysis, ProductAnalysis, ProjectAnalysis

API_VERSION = 1


class InputScope(StrEnum):
    """What can change a gate's answer. It decides the gate's cache key and evidence."""

    CLOSURE = "closure"  # this product, its upstream products, and their source schemas
    PROJECT = "project"  # every product, for gates that look at consumers


class EmptyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")


@dataclass
class GateContext:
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
    # Bump when the gate's logic changes, so cached results and old evidence go stale.
    version: ClassVar[str] = "1"
    kind: ClassVar[GateKind] = GateKind.DETERMINISTIC
    scope: ClassVar[InputScope] = InputScope.CLOSURE
    Config: ClassVar[type[BaseModel]] = EmptyConfig

    def extra_inputs(self, ctx: GateContext) -> Any:
        """Anything else this gate's answer depends on, such as files outside the product."""
        return None

    def cacheable(self, ctx: GateContext) -> bool:
        return self.kind is GateKind.DETERMINISTIC

    @abstractmethod
    def run(self, ctx: GateContext) -> GateOutcome | Iterable[Finding]: ...


@dataclass(frozen=True)
class RuleDoc:
    """Powers `dpf explain <rule>`. Every rule should tell an agent how to fix it."""

    id: str
    summary: str
    explanation: str = ""
    fix: str = ""


@dataclass
class LintContext:
    project: Project
    product: Product
    analysis: ProductAnalysis
    model: ModelAnalysis


# A SQL lint rule without writing a whole gate. It runs inside the sql.lint gate.
LintRule = Callable[[LintContext], Iterable[Finding]]


@dataclass
class ArtifactContext:
    project: Project
    project_analysis: ProjectAnalysis
    compiled: CompiledProduct
    options: dict[str, Any] = field(default_factory=dict)


# Returns {relative path: file content}. Must be deterministic: codegen.verify enforces it.
ArtifactGenerator = Callable[[ArtifactContext], dict[str, str]]


class PipelineEvent(StrEnum):
    GATE_FINISHED = "gate_finished"
    PIPELINE_FINISHED = "pipeline_finished"


Hook = Callable[[PipelineEvent, Any], None]
