"""Generators for new projects, products, plugins, and CI wiring."""

from __future__ import annotations

from pathlib import Path

from dpf.errors import FactoryError

FACTORY_YAML = """\
name: {name}
# Each catalog lists source tables and their physical Trino names, for example:
# catalogs:
#   core: {{adapter: yaml, path: catalogs/core.yaml}}
catalogs: {{}}
environments:
  ci:
    catalog: lake_ci
    as_of: "2025-01-01T00:00:00"
  prod:
    catalog: lake
    require_release: true
"""

PRODUCT_YAML = """\
name: {name}
version: 0.1.0
owner: team@example.com
domain: TODO
description: TODO one paragraph on what this product is and who it serves.
use_cases:
  - name: TODO
    consumer: TODO
    description: TODO
consumes:
  sources: []
  products: []
"""

CONTRACT_YAML = """\
outputs: {}
sla:
  freshness: 30h
  schedule: 6h
"""

README = """\
# {name}

## Purpose

## Grain

## Usage

## Limitations
"""

PLUGIN = '''\
"""Plugin {name}. Enable it in factory.yaml under plugins: [{{path: plugins/{name}.py}}]."""

from dpf.plugins import Gate, GateContext, LintContext, PluginRegistry, RuleDoc, Severity

DPF_API_VERSION = 1


class ExampleGate(Gate):
    """Run it by adding `- uses: {name}.example` to a pipeline stage in factory.yaml."""

    id = "{name}.example"
    summary = "Describe what this gate proves"

    def run(self, ctx: GateContext):
        if not ctx.product.tags:
            yield ctx.finding("{upper}001", "Products should have tags", Severity.WARNING)


def example_rule(ctx: LintContext):
    """Runs for every model, inside the sql.lint gate."""
    return []


def register(registry: PluginRegistry, options: dict) -> None:
    registry.add_gate(ExampleGate)
    registry.add_lint_rule(
        "{name}.example_rule",
        example_rule,
        RuleDoc("{upper}001", "Explain the rule", "Why it matters.", "How to fix it."),
    )
'''

GITHUB_WORKFLOW = """\
name: data-products
on:
  pull_request:
  push:
    branches: [main]
jobs:
  verify:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      security-events: write
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v5
      - run: uv sync
      - name: Annotate the pull request
        run: uv run dpf verify --format github
        continue-on-error: true
      - name: Verify every product
        run: uv run dpf verify --format sarif --output dpf.sarif
      - uses: github/codeql-action/upload-sarif@v3
        if: always()
        with:
          sarif_file: dpf.sarif
"""


def _write_new(path: Path, content: str) -> None:
    if path.exists():
        raise FactoryError(f"Refusing to overwrite {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def init_project(directory: Path, name: str) -> None:
    _write_new(directory / "factory.yaml", FACTORY_YAML.format(name=name))
    (directory / "products").mkdir(parents=True, exist_ok=True)
    (directory / "catalogs").mkdir(parents=True, exist_ok=True)
    gitignore = directory / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text(".dpf/\ntarget/\n")


def new_product(products_dir: Path, name: str) -> Path:
    directory = products_dir / name
    if directory.exists():
        raise FactoryError(f"Product {name} already exists at {directory}")
    _write_new(directory / "product.yaml", PRODUCT_YAML.format(name=name))
    _write_new(directory / "contract.yaml", CONTRACT_YAML)
    _write_new(directory / "docs" / "README.md", README.format(name=name))
    (directory / "models").mkdir(parents=True)
    return directory


def new_plugin(root: Path, name: str) -> Path:
    path = root / "plugins" / f"{name}.py"
    _write_new(path, PLUGIN.format(name=name, upper=name.upper()))
    return path


def write_github_workflow(root: Path) -> Path:
    path = root / ".github" / "workflows" / "data-products.yml"
    _write_new(path, GITHUB_WORKFLOW)
    return path
