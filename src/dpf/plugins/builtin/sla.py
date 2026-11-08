"""sla.budget: the promised freshness is achievable given input SLAs and the build schedule.

Written against the public API only, like a user plugin."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

from dpf.plugins import (
    API_VERSION,
    Finding,
    Gate,
    GateContext,
    Registry,
    RuleDoc,
    Severity,
)
from dpf.plugins import format_duration as fmt

DPF_API_VERSION = API_VERSION


class SlaBudgetGate(Gate):
    id = "sla.budget"
    summary = "The promised freshness is achievable given input SLAs and the build schedule"

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        contract_file = f"{ctx.product.rel_dir}/contract.yaml"
        sla = ctx.product.contract.sla
        if sla.freshness < sla.schedule:
            yield ctx.finding(
                "SLA001",
                f"Freshness {fmt(sla.freshness)} is shorter than the build schedule "
                f"{fmt(sla.schedule)}",
                file=contract_file,
            )
        for ref in ctx.product.spec.consumes.sources:
            table = ctx.project.source_table(ref)
            if table is None:
                continue
            if table.freshness_sla is None:
                yield ctx.finding(
                    "SLA003",
                    f"Source {ref} declares no freshness_sla, so the budget can't be proven",
                    Severity.WARNING,
                    file=contract_file,
                )
                continue
            lateness = table.stream.allowed_lateness if table.stream else timedelta(0)
            need = table.freshness_sla + lateness + sla.schedule
            if need > sla.freshness:
                yield ctx.finding(
                    "SLA002",
                    f"Freshness {fmt(sla.freshness)} is impossible: {ref} may be "
                    f"{fmt(table.freshness_sla)} stale with {fmt(lateness)} lateness, plus a "
                    f"{fmt(sla.schedule)} schedule, totalling {fmt(need)}",
                    file=contract_file,
                    hint="Relax the SLA, or build more often.",
                )
        for dependency in ctx.product.spec.consumes.products:
            upstream = ctx.project.products.get(dependency)
            if upstream is None:
                continue
            need = upstream.contract.sla.freshness + sla.schedule
            if need > sla.freshness:
                yield ctx.finding(
                    "SLA002",
                    f"Freshness {fmt(sla.freshness)} is impossible: {upstream.name} guarantees "
                    f"only {fmt(upstream.contract.sla.freshness)}, plus a {fmt(sla.schedule)} "
                    f"schedule, totalling {fmt(need)}",
                    file=contract_file,
                )


RULE_DOCS = [
    RuleDoc("SLA001", "The freshness SLA is shorter than the build schedule"),
    RuleDoc(
        "SLA002",
        "The freshness SLA cannot be met given its inputs",
        "The promised freshness must cover input staleness plus the wait for the next build.",
    ),
    RuleDoc("SLA003", "An input declares no freshness SLA, so the budget is unprovable"),
]


def register(registry: Registry, options: dict[str, Any]) -> None:
    registry.add_gate(SlaBudgetGate)
    for doc in RULE_DOCS:
        registry.add_rule_doc(doc)
