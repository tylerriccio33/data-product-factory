"""The result vocabulary shared by every gate, reporter, and agent-facing output."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from dpf.hashing import digest


class Severity(StrEnum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class Status(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    # Waiting on an agent or human verdict, which is not the same as being wrong.
    PENDING = "pending"
    SKIPPED = "skipped"
    # Not run because something it depends on did not pass.
    BLOCKED = "blocked"
    # The gate itself crashed: no claim either way about the product.
    ERRORED = "errored"


class GateKind(StrEnum):
    # Pure function of the fingerprinted inputs, so results may be cached and replayed.
    DETERMINISTIC = "deterministic"
    # Judgement made outside the factory, with its evidence checked deterministically.
    AGENTIC = "agentic"
    # Outside tooling that may or may not be reproducible, so it never caches by default.
    EXTERNAL = "external"


class Finding(BaseModel):
    rule: str
    severity: Severity
    message: str
    file: str | None = None
    line: int | None = None
    column: int | None = None
    hint: str | None = None
    waived_by: str | None = None

    @property
    def identity(self) -> str:
        """Stable across line-number churn, so waivers survive unrelated edits."""
        return digest([self.rule, self.file, self.message])[:12]


class GateOutcome(BaseModel):
    """What a gate returns. The pipeline decides the final status from the findings."""

    findings: list[Finding] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    status: Status | None = None
    next_action: str | None = None


class GateResult(BaseModel):
    gate_id: str
    uses: str
    kind: GateKind
    product: str
    status: Status
    findings: list[Finding] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    fingerprint: str = ""
    cached: bool = False
    duration_ms: int = 0
    stage: str = ""
    next_action: str | None = None

    @property
    def blocking(self) -> bool:
        return self.status in {Status.FAILED, Status.ERRORED, Status.BLOCKED, Status.PENDING}
