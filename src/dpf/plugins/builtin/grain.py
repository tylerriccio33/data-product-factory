"""grain.proof: statically prove each output's grain from GROUP BYs, keys, and to-one joins."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from dpf.findings import Finding
from dpf.plugins import API_VERSION, Gate, GateContext, Registry, RuleDoc
from dpf.sql.grain import proves_grain

DPF_API_VERSION = API_VERSION


class GrainProofGate(Gate):
    id = "grain.proof"
    summary = "Statically prove each output's grain from GROUP BYs, keys, and to-one joins"
    needs = ("sql.lint",)

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        for name, output in sorted(ctx.product.contract.outputs.items()):
            model = ctx.analysis.models.get(name)
            if model is None or model.qualified is None:
                continue
            if not proves_grain(model.keys, output.grain):
                found = sorted(sorted(key) for key in model.keys)
                yield ctx.finding(
                    "GRAIN001",
                    f"Cannot prove {name} is unique on {output.grain}. Provable keys: "
                    f"{found or 'none'}",
                    file=model.model.path,
                    hint="Aggregate before joining so that each join is to-one on a known key. "
                    "Run `dpf done --explain GRAIN001`.",
                )


RULE_DOCS = [
    RuleDoc(
        "GRAIN001",
        "The contract's grain could not be proven from the SQL",
        "The prover follows GROUP BY, DISTINCT, a row_number() subquery filtered to rn = 1, and "
        "to-one joins on a "
        "known key. A join on anything else may fan out rows.",
        "Aggregate before joining, or add a primary_key to the source catalog.",
    ),
]


def register(registry: Registry, options: dict[str, Any]) -> None:
    registry.add_gate(GrainProofGate)
    for doc in RULE_DOCS:
        registry.add_rule_doc(doc)
