"""The `dpf lint` report, in ruff's style: findings first, then one line per product and a summary.

Passing gates are not listed; only findings and gates that did not run cleanly are.
"""

from __future__ import annotations

from dpf import style
from dpf.findings import Finding, GateResult, Severity, Status
from dpf.pipeline import PipelineRun


def location(finding: Finding) -> str:
    """`path:line:col:` with the path bold and the separators dim; empty without a file."""
    if not finding.file:
        return ""
    sep = style.dim
    parts = [style.bold(finding.file)]
    for number in (finding.line, finding.column):
        if finding.line is None or number is None:
            break
        parts.append(sep(":") + sep(str(number)))
    return "".join(parts) + sep(":")


def finding_lines(finding: Finding, prefix: str = "") -> list[str]:
    where = location(finding) or style.bold(prefix.rstrip(": ") or "dpf") + style.dim(":")
    lines = [f"{where} {style.rule(finding.rule, finding.severity)} {finding.message}"]
    if finding.hint:
        lines.append(style.help_line(finding.hint))
    return lines


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'s' if count != 1 else ''}"


def _shown(result: GateResult) -> list[Finding]:
    if result.status is Status.BLOCKED:
        return []
    return [f for f in result.findings if f.severity is not Severity.INFO]


def _product_line(product: str, results: list[GateResult]) -> str:
    errors = sum(f.severity is Severity.ERROR for r in results for f in _shown(r))
    warnings = sum(f.severity is Severity.WARNING for r in results for f in _shown(r))
    broken = [r.gate_id for r in results if r.status in {Status.FAILED, Status.ERRORED}]
    held = [r.gate_id for r in results if r.status is Status.BLOCKED]
    skipped = sum(r.status is Status.SKIPPED for r in results)
    passed = sum(r.status is Status.PASSED for r in results)
    if broken or held:
        counts = [_plural(errors, "error")] if errors else []
        if warnings:
            counts.append(_plural(warnings, "warning"))
        detail = ", ".join(counts + [f"{g} failed" for g in broken if not errors])
        if held:
            detail += f"{', ' if detail else ''}held: {', '.join(held)}"
        return f"{style.bold(product)}: {style.bad('FAILED')} ({detail})"
    note = f"{_plural(passed, 'gate')} passed" + (f", {skipped} skipped" if skipped else "")
    if warnings:
        note += f", {_plural(warnings, 'warning')}"
    return f"{style.bold(product)}: {style.good('ok')} ({note})"


def text_report(run: PipelineRun, fixed: int | None = None) -> str:
    """`fixed` is the number of files `--fix` rewrote, or None when --fix was not used."""
    lines: list[str] = []
    errors = 0
    for finding in run.load_findings:
        lines.extend(finding_lines(finding))
        errors += finding.severity is Severity.ERROR
    for finding in run.warnings:
        lines.append(f"{style.warn('warning:')} {finding.rule} {finding.message}")
    products = list(dict.fromkeys(r.product for r in run.results))
    for product in products:
        for result in run.for_product(product):
            if result.status is Status.ERRORED and not result.findings:
                lines.append(f"{style.bold(product)}: {style.bad(result.gate_id)} crashed")
                errors += 1
            for finding in _shown(result):
                lines.extend(finding_lines(finding, product))
                errors += finding.severity is Severity.ERROR
    if lines:
        lines.append("")
    lines.extend(_product_line(p, run.for_product(p)) for p in products)
    lines.append("")
    if fixed is not None:
        lines.append(f"Fixed {_plural(fixed, 'file')}." if fixed else "Nothing to fix.")
    if run.exit_code == 0:
        lines.append(style.good("All checks passed!"))
    elif not errors:
        lines.append(style.bad("Checks failed."))
    else:
        tail = f"{_plural(errors, 'error')} remaining." if fixed is not None else None
        lines.append(style.bad(tail or f"Found {_plural(errors, 'error')}."))
    return "\n".join(lines)
