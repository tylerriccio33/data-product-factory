"""The `dpf lint` report: plain text, one line per gate, then its findings."""

from __future__ import annotations

from dpf.findings import Finding, GateResult, Severity, Status
from dpf.pipeline import PipelineRun

_ICONS = {
    Status.PASSED: "ok",
    Status.FAILED: "FAIL",
    Status.SKIPPED: "skip",
    Status.BLOCKED: "held",
    Status.ERRORED: "ERR!",
}


def _location(finding: Finding) -> str:
    if finding.file and finding.line:
        return f"{finding.file}:{finding.line}: "
    return f"{finding.file}: " if finding.file else ""


def _gate_line(result: GateResult) -> str:
    suffix = f"  ({result.duration_ms}ms)" if result.duration_ms else ""
    return f"  [{_ICONS[result.status]:>4}] {result.gate_id}{suffix}"


def text_report(run: PipelineRun) -> str:
    lines: list[str] = []
    for finding in run.load_findings:
        lines.append(f"{_location(finding)}{finding.rule} {finding.message}")
        if finding.hint:
            lines.append(f"    fix: {finding.hint}")
    for finding in run.warnings:
        lines.append(f"warning: {finding.rule} {finding.message}")
    products = list(dict.fromkeys(r.product for r in run.results))
    for product in products:
        lines.append(f"{product}")
        for result in run.for_product(product):
            lines.append(_gate_line(result))
            for finding in result.findings:
                if result.status is Status.BLOCKED:
                    continue
                if finding.severity is Severity.INFO:
                    continue
                level = finding.severity.value.upper()
                lines.append(f"      {level} {finding.rule} {_location(finding)}{finding.message}")
                if finding.hint:
                    lines.append(f"        fix: {finding.hint}")
        lines.append("")
    lines.append(f"Result: {'PASSED' if run.exit_code == 0 else 'FAILED'}")
    return "\n".join(lines)
