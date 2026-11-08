"""The base classes and contexts of the plugin API. Plugins import them from `dpf.plugins`.

A context holds the factory's real objects (`Project`, `Product`, the analyses, the compiled
plan), not copies. Read them; never change them: a plugin that mutates the project breaks
determinism for everything that runs after it.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar

from pydantic import BaseModel
from sqlglot import exp

from dpf.findings import Finding, GateKind, GateOutcome, Severity

if TYPE_CHECKING:
    from dpf.codegen import CompiledProduct
    from dpf.project import Product, Project
    from dpf.sql.analysis import ModelAnalysis, ProductAnalysis, ProjectAnalysis

API_VERSION = 2


@dataclass(frozen=True, kw_only=True)
class _Context:
    project: Project
    project_analysis: ProjectAnalysis
    product: Product
    env: str

    @property
    def analysis(self) -> ProductAnalysis:
        """This product's models, their lineage and their parse findings."""
        return self.project_analysis.of(self.product.name)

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


@dataclass(frozen=True, kw_only=True)
class GateContext(_Context):
    gate_id: str

    def compiled(self) -> CompiledProduct:
        """The compiled plan of this product in `env`."""
        from dpf.codegen import compile_product

        return compile_product(self.project, self.project_analysis, self.product.name, self.env)

    def bundle(self) -> dict[str, str]:
        """The complete generated bundle, artifacts included, as {relative path: content}."""
        from dpf.codegen import render_bundle

        return render_bundle(self.project, self.project_analysis, self.compiled())


@dataclass(frozen=True, kw_only=True)
class LintContext(_Context):
    model: ModelAnalysis

    def finding(  # type: ignore[override]
        self,
        rule: str,
        message: str,
        severity: Severity = Severity.ERROR,
        node: exp.Expr | None = None,
        hint: str | None = None,
        line: int | None = None,
    ) -> Finding:
        """A finding located in this model's file, at `line`, else at `node`'s line."""
        from dpf.sql.analysis import node_line

        return Finding(
            rule=rule,
            severity=severity,
            message=message,
            file=self.model.path,
            line=line or (node_line(node) if node is not None else None),
            hint=hint,
        )


@dataclass(frozen=True, kw_only=True)
class ArtifactContext(_Context):
    """An artifact generator sees the plan it contributes to, not the bundle it is part of."""

    compiled: CompiledProduct


class Gate(ABC):
    """A check that runs once per product. Subclass, set `id`, implement `run`, register it.

    A registered gate always runs: registering is enabling. Options reach a gate through the
    plugin's `register(registry, options)`, by building the class from them.
    """

    id: ClassVar[str]
    summary: ClassVar[str] = ""
    kind: ClassVar[GateKind] = GateKind.DETERMINISTIC
    # Ids of gates registered earlier. If one of them does not pass, this gate is blocked.
    needs: ClassVar[tuple[str, ...]] = ()

    @abstractmethod
    def run(self, ctx: GateContext) -> GateOutcome | Iterable[Finding]: ...


@dataclass(frozen=True)
class RuleDoc:
    """Powers the rule reference in docs/RULES.md. Every rule should tell an agent how to fix it."""

    id: str
    summary: str
    explanation: str = ""
    fix: str = ""


class Criterion(BaseModel):
    id: str
    question: str
    requires_citation: bool = True


class Rubric(BaseModel):
    """The questions an agent review will answer. Reviews are a stub: see the `review` plugin."""

    id: str
    title: str
    instructions: str
    criteria: list[Criterion]


# A SQL lint rule without writing a whole gate. It runs inside the sql.lint gate, once per model.
# It must be a pure function of the context: deterministic, no I/O, no mutation.
LintRule = Callable[[LintContext], Iterable[Finding]]

# Returns {relative path: file content}, added to every product's bundle. Must be deterministic:
# codegen.verify enforces it.
ArtifactGenerator = Callable[[ArtifactContext], dict[str, str]]


class PipelineEvent(StrEnum):
    GATE_FINISHED = "gate_finished"  # the hook gets a GateResult
    PIPELINE_FINISHED = "pipeline_finished"  # the hook gets the PipelineRun
