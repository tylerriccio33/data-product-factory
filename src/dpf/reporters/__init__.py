"""Output formats: for people, for agents, and for whatever CI system is in use."""

from __future__ import annotations

import json
from xml.etree import ElementTree as ET

from dpf.findings import Finding, GateResult, Severity, Status
from dpf.pipeline import FULL_PROFILE, as_json
from dpf.plugins.views import RunSummary

_ICONS = {
    Status.PASSED: "ok",
    Status.FAILED: "FAIL",
    Status.PENDING: "WAIT",
    Status.SKIPPED: "skip",
    Status.BLOCKED: "held",
    Status.ERRORED: "ERR!",
}


def _location(finding: Finding) -> str:
    if finding.file and finding.line:
        return f"{finding.file}:{finding.line}: "
    return f"{finding.file}: " if finding.file else ""


def _gate_line(result: GateResult) -> str:
    extras = []
    if result.duration_ms:
        extras.append(f"{result.duration_ms}ms")
    if "score" in result.metrics:
        extras.append(f"score {result.metrics['score']:.0%}")
    if "checks" in result.metrics:
        extras.append(f"{result.metrics['checks']} checks")
    suffix = f"  ({', '.join(extras)})" if extras else ""
    return f"  [{_ICONS[result.status]:>4}] {result.gate_id}{suffix}"


def text_report(run: RunSummary) -> str:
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
                if finding.severity is Severity.INFO and result.status is not Status.PENDING:
                    continue
                waived = "  [waived]" if finding.waived_by else ""
                level = finding.severity.value.upper()
                lines.append(
                    f"      {level} {finding.rule} {_location(finding)}{finding.message}{waived}"
                )
                if finding.hint and not finding.waived_by:
                    lines.append(f"        fix: {finding.hint}")
        lines.append("")
    # Only the full pipeline, reviews included, earns the word proven.
    passed = "PROVEN" if run.profile == FULL_PROFILE else "STATIC CHECKS PASSED (reviews not run)"
    verdicts = {0: passed, 1: "FAILED", 3: "WAITING ON REVIEW"}
    lines.append(f"Result: {verdicts[run.exit_code]}")
    if run.next_actions:
        lines.append("Next:")
        lines.extend(f"  {action}" for action in run.next_actions)
    return "\n".join(lines)


def json_report(run: RunSummary) -> str:
    return as_json(run)


def _all_findings(run: RunSummary) -> list[tuple[str, Finding]]:
    pairs = [("factory", f) for f in run.load_findings]
    pairs.extend((r.product, f) for r in run.results for f in r.findings)
    return pairs


def sarif_report(run: RunSummary) -> str:
    """SARIF 2.1.0, as understood by GitHub code scanning and many other platforms."""
    levels = {Severity.ERROR: "error", Severity.WARNING: "warning", Severity.INFO: "note"}
    results = []
    for product, finding in _all_findings(run):
        if finding.waived_by or finding.rule == "GATE001":
            continue
        result: dict = {
            "ruleId": finding.rule,
            "level": levels[finding.severity],
            "message": {"text": f"[{product}] {finding.message}"},
        }
        if finding.file and not finding.file.startswith("<"):
            location: dict = {"artifactLocation": {"uri": finding.file}}
            if finding.line:
                location["region"] = {"startLine": finding.line}
            result["locations"] = [{"physicalLocation": location}]
        results.append(result)
    return json.dumps(
        {
            "version": "2.1.0",
            "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
            "runs": [{"tool": {"driver": {"name": "dpf"}}, "results": results}],
        },
        indent=2,
    )


def junit_report(run: RunSummary) -> str:
    suites = ET.Element("testsuites")
    for product in dict.fromkeys(r.product for r in run.results):
        results = run.for_product(product)
        suite = ET.SubElement(suites, "testsuite", name=product, tests=str(len(results)))
        for result in results:
            case = ET.SubElement(
                suite,
                "testcase",
                name=result.gate_id,
                classname=f"{product}.{result.stage}",
                time=f"{result.duration_ms / 1000:.3f}",
            )
            messages = "\n".join(
                f"{f.rule} {_location(f)}{f.message}"
                for f in result.findings
                if f.severity is Severity.ERROR and not f.waived_by
            )
            if result.status in {Status.FAILED, Status.ERRORED}:
                ET.SubElement(case, "failure", message=result.status.value).text = messages
            elif result.status in {Status.PENDING, Status.BLOCKED, Status.SKIPPED}:
                ET.SubElement(case, "skipped", message=result.status.value)
    return ET.tostring(suites, encoding="unicode")


def github_report(run: RunSummary) -> str:
    """GitHub Actions workflow commands, which annotate the changed lines in a pull request."""
    commands = {Severity.ERROR: "error", Severity.WARNING: "warning", Severity.INFO: "notice"}
    lines = []
    for product, finding in _all_findings(run):
        if finding.waived_by or finding.rule == "GATE001":
            continue
        where = ""
        if finding.file and not finding.file.startswith("<"):
            where = f" file={finding.file}"
            if finding.line:
                where += f",line={finding.line}"
        message = finding.message.replace("\n", "%0A")
        lines.append(f"::{commands[finding.severity]}{where}::[{product}] {finding.rule} {message}")
    return "\n".join(lines)
