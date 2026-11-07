"""The universal CI plug: run any external tool, in any language, as a pipeline gate."""

from __future__ import annotations

import json
import shlex
import subprocess
from collections.abc import Iterable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from dpf.codegen import bundle_dir, write_bundle
from dpf.codegen import compile_product as _compile
from dpf.codegen import render_bundle as _render
from dpf.findings import Finding, GateKind, GateOutcome, Severity
from dpf.hashing import digest, hash_file
from dpf.plugins.api import Gate, GateContext


class CommandConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Placeholders: {product} {product_dir} {bundle_dir} {version}
    run: list[str] | str
    # dpf: JSON with a findings list. sarif: any SARIF 2.1 tool. exit-code: non-zero fails.
    format: Literal["dpf", "sarif", "exit-code"] = "dpf"
    # Declare true to opt into caching and to have evidence treat results as reproducible.
    deterministic: bool = False
    # Project files this tool's answer depends on, normally including the tool itself.
    inputs: list[str] = Field(default_factory=list)
    timeout_seconds: int = 120
    rule: str = "EXT001"


_SARIF_LEVELS = {"error": Severity.ERROR, "warning": Severity.WARNING, "note": Severity.INFO}


def parse_sarif(document: dict[str, Any], default_rule: str) -> list[Finding]:
    findings: list[Finding] = []
    for run in document.get("runs", []):
        for result in run.get("results", []):
            location = (result.get("locations") or [{}])[0].get("physicalLocation", {})
            findings.append(
                Finding(
                    rule=result.get("ruleId", default_rule),
                    severity=_SARIF_LEVELS.get(result.get("level", "warning"), Severity.WARNING),
                    message=result.get("message", {}).get("text", "(no message)"),
                    file=location.get("artifactLocation", {}).get("uri"),
                    line=location.get("region", {}).get("startLine"),
                )
            )
    return findings


class CommandGate(Gate):
    id = "command"
    summary = "Run any external tool as a gate, reading dpf JSON, SARIF, or an exit code"
    kind = GateKind.EXTERNAL
    Config = CommandConfig

    def cacheable(self, ctx: GateContext) -> bool:
        return ctx.config.deterministic

    def extra_inputs(self, ctx: GateContext) -> object:
        return digest(
            {path: hash_file(ctx.project.root / path) for path in sorted(ctx.config.inputs)}
        )

    def _payload(self, ctx: GateContext) -> dict[str, Any]:
        lineage = {
            output: {
                column: sorted(str(ref) for ref in refs)
                for column, refs in ctx.analysis.lineage.get(output, {}).items()
            }
            for output in ctx.product.contract.outputs
        }
        return {
            "api_version": 1,
            "product": ctx.product.name,
            "version": ctx.product.spec.version,
            "product_dir": ctx.product.rel_dir,
            "contract": ctx.product.contract.model_dump(mode="json"),
            "models": {m.name: {"path": m.path, "sql": m.sql} for m in ctx.product.models.values()},
            "lineage": lineage,
        }

    def run(self, ctx: GateContext) -> GateOutcome | Iterable[Finding]:
        config: CommandConfig = ctx.config
        name = ctx.product.name
        compiled = _compile(ctx.project, ctx.project_analysis, name, ctx.env)
        directory = bundle_dir(ctx.project, ctx.env, name)
        write_bundle(directory, _render(ctx.project, ctx.project_analysis, compiled))
        values = {
            "product": name,
            "product_dir": ctx.product.rel_dir,
            "bundle_dir": directory.relative_to(ctx.project.root).as_posix(),
            "version": ctx.product.spec.version,
        }
        argv = shlex.split(config.run) if isinstance(config.run, str) else config.run
        argv = [part.format(**values) for part in argv]
        try:
            # argv comes only from the project's own factory.yaml, and no shell is involved.
            process = subprocess.run(
                argv,
                cwd=ctx.project.root,
                input=json.dumps(self._payload(ctx)),
                capture_output=True,
                text=True,
                timeout=config.timeout_seconds,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return [ctx.finding("EXT002", f"{argv[0]} could not complete: {exc}")]

        if config.format == "exit-code":
            if process.returncode == 0:
                return []
            output = (process.stdout + process.stderr).strip()[-2000:]
            return [ctx.finding(config.rule, f"{argv[0]} exited {process.returncode}: {output}")]

        try:
            document = json.loads(process.stdout)
        except json.JSONDecodeError:
            detail = process.stderr.strip()[-500:]
            return [
                ctx.finding(
                    "EXT002",
                    f"{argv[0]} exited {process.returncode} without valid JSON output: {detail}",
                )
            ]
        if config.format == "sarif":
            return parse_sarif(document, config.rule)
        try:
            findings = [
                Finding.model_validate({"rule": config.rule, "severity": "error", **raw})
                for raw in document.get("findings", [])
            ]
        except ValidationError as exc:
            return [ctx.finding("EXT002", f"{argv[0]} reported invalid findings: {exc}")]
        return GateOutcome(findings=findings, metrics=document.get("metrics", {}))
