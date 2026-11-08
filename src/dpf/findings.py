"""The result vocabulary shared by every gate, report, and agent-facing output."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class Severity(StrEnum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class Status(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"
    # Not run because something it depends on did not pass.
    BLOCKED = "blocked"
    # The gate itself crashed: no claim either way about the product.
    ERRORED = "errored"


class GateKind(StrEnum):
    # Pure function of its inputs, so the result is reproducible.
    DETERMINISTIC = "deterministic"
    # Judgement made by an outside agent.
    AGENTIC = "agentic"
    # Outside tooling that may or may not be reproducible, so its result may not be reproducible.
    EXTERNAL = "external"
    # Runs the bundle on a local engine against fixture data. Not part of `dpf lint`.
    RUNTIME = "runtime"


class Finding(BaseModel):
    rule: str
    severity: Severity
    message: str
    file: str | None = None
    line: int | None = None
    column: int | None = None
    hint: str | None = None


class GateOutcome(BaseModel):
    """What a gate returns. The pipeline decides the final status from the findings."""

    findings: list[Finding] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    status: Status | None = None


class GateResult(BaseModel):
    gate_id: str
    plugin: str  # the plugin that registered the gate, e.g. builtin:sql_lint
    kind: GateKind
    product: str
    status: Status
    findings: list[Finding] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    duration_ms: int = 0

    @property
    def blocking(self) -> bool:
        return self.status in {Status.FAILED, Status.ERRORED, Status.BLOCKED}
