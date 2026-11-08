"""docs.coverage and docs.examples: every output and column is documented, the README is complete
and current, and every SQL example in it resolves.

Options (docs.coverage): `required_sections`, `min_description_length` (15), `min_use_cases` (2)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlglot.optimizer.qualify import qualify

from dpf.findings import Finding
from dpf.plugins import API_VERSION, Gate, GateContext, Registry, RuleDoc
from dpf.scaffold import PLACEHOLDER
from dpf.sql.analysis import (
    DIALECT,
    parse_query,
    schema_for,
)

DPF_API_VERSION = API_VERSION


class DocsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    required_sections: list[str] = Field(
        default_factory=lambda: ["Purpose", "Grain", "Usage", "Limitations"]
    )
    min_description_length: int = 15
    # A data product serves several purposes. One consumer suggests a mart, not a product.
    min_use_cases: int = 2


def _placeholders(ctx: GateContext) -> Iterator[Finding]:
    """DOC006: scaffold placeholders left in product.yaml, contract.yaml, the README, and in an
    example catalog the product still consumes. Only the scaffold's marker counts."""
    product = ctx.product
    files = [f"{product.rel_dir}/{name}" for name in ("product.yaml", "contract.yaml")]
    files.append(f"{product.rel_dir}/docs/README.md")
    own = len(files)
    for source in product.spec.consumes.sources:
        catalog = source.partition(".")[0]
        config = ctx.project.config.catalogs.get(catalog)
        path = getattr(config, "path", None)
        if isinstance(path, str) and path not in files:
            files.append(path)
    for index, rel in enumerate(files):
        path = ctx.project.root / rel
        if not path.is_file():
            continue
        for number, line in enumerate(path.read_text().splitlines(), start=1):
            if PLACEHOLDER not in line:
                continue
            yield ctx.finding(
                "DOC006",
                f"Scaffold placeholder left: {line.strip()[:70]}",
                file=rel,
                line=number,
                hint=(
                    "Replace the example catalog with the real one, or delete its TODO note."
                    if index >= own
                    else f"Replace the {PLACEHOLDER} text with the real content."
                ),
            )


class DocsCoverageGate(Gate):
    id = "docs.coverage"
    summary = "Every output and column is documented, and the README is complete and not stale"
    options = DocsConfig()

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        product = ctx.product
        readme_path = f"{product.rel_dir}/docs/README.md"
        contract_file = f"{product.rel_dir}/contract.yaml"
        yield from _placeholders(ctx)
        real_use_cases = [
            u
            for u in product.spec.use_cases
            if PLACEHOLDER not in f"{u.name} {u.consumer} {u.description}"
        ]
        if len(real_use_cases) < self.options.min_use_cases:
            yield ctx.finding(
                "DOC005",
                f"{len(real_use_cases)} real use case(s) declared, at least "
                f"{self.options.min_use_cases} required",
                file=f"{product.rel_dir}/product.yaml",
                hint="List real consumers under use_cases. If there's only one, build a mart.",
            )
        minimum = self.options.min_description_length
        for name, output in sorted(product.contract.outputs.items()):
            if len(output.description) < minimum:
                yield ctx.finding(
                    "DOC003", f"Output {name} has no real description", file=contract_file
                )
            for column in output.columns:
                if len(column.description) < minimum:
                    yield ctx.finding(
                        "DOC003",
                        f"{name}.{column.name} needs a description of at least {minimum} chars",
                        file=contract_file,
                    )
        if product.readme is None:
            yield ctx.finding("DOC001", "docs/README.md is missing", file=readme_path)
            return
        headings = re.findall(r"^#+\s+(.+?)\s*$", product.readme, flags=re.M)
        for section in self.options.required_sections:
            if section.lower() not in {h.lower() for h in headings}:
                yield ctx.finding(
                    "DOC002", f"README is missing the section '{section}'", file=readme_path
                )
        for match in re.finditer(r"`(\w+)\.(\w+)`", product.readme):
            output_name, column_name = match[1], match[2]
            output = product.contract.outputs.get(output_name)
            if output and output.column(column_name) is None:
                yield ctx.finding(
                    "DOC004",
                    f"README mentions `{output_name}.{column_name}`, which isn't in the contract",
                    file=readme_path,
                    line=product.readme[: match.start()].count("\n") + 1,
                )


class DocExamplesGate(Gate):
    id = "docs.examples"
    summary = "Every SQL example in the README resolves against the contracts, so docs can't rot"
    needs = ("sql.lint",)

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        readme = ctx.product.readme
        if readme is None:
            return
        file = f"{ctx.product.rel_dir}/docs/README.md"
        schema = schema_for(ctx.project, ctx.product, include_self=True)
        for block in re.finditer(r"```sql\n(.*?)```", readme, flags=re.S):
            line = readme[: block.start()].count("\n") + 1
            try:
                qualify(
                    parse_query(block[1]),
                    schema=schema,
                    dialect=DIALECT,
                    validate_qualify_columns=True,
                    quote_identifiers=False,
                )
            except Exception as exc:  # a broken example is exactly what this gate finds
                yield ctx.finding(
                    "DOC010",
                    f"README SQL example doesn't work: {str(exc).splitlines()[0]}",
                    file=file,
                    line=line,
                )


RULE_DOCS = [
    RuleDoc("DOC001", "docs/README.md is missing"),
    RuleDoc("DOC002", "The README lacks a required section"),
    RuleDoc("DOC003", "A column or output is undocumented"),
    RuleDoc("DOC004", "The README mentions a column that doesn't exist"),
    RuleDoc("DOC005", "Too few use cases are declared for this to be a data product"),
    RuleDoc(
        "DOC006",
        "A scaffold placeholder is still in product.yaml, contract.yaml, the README, or an "
        "example catalog the product consumes",
        "`dpf init` fills these files with text marked TODO(dpf). The example source catalog "
        "it writes is plain, so querying it is fine; a catalog you mark TODO(dpf) yourself is "
        "reported too. Leaving any of it means the product is not finished. Only that marker "
        "counts: ordinary prose that mentions TODO does not. Placeholder use cases do not "
        "satisfy DOC005.",
        "Replace each TODO(dpf) text with real content. For a catalog you marked, write the "
        "real catalog (or delete the TODO note once it is real).",
    ),
    RuleDoc("DOC010", "A SQL example in the README doesn't work"),
]


def register(registry: Registry, options: dict[str, Any]) -> None:
    config = DocsConfig.model_validate(options)
    registry.add_gate(type(DocsCoverageGate.__name__, (DocsCoverageGate,), {"options": config}))
    registry.add_gate(DocExamplesGate)
    for doc in RULE_DOCS:
        registry.add_rule_doc(doc)
