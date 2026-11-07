"""Generators for new projects, products, and plugins."""

from __future__ import annotations

import re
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

# The first model's placeholder. `dpf done` keeps "SQL written" open while this text is present.
PLACEHOLDER_MARKER = "TODO: replace this placeholder"

MODEL_SQL = """\
-- TODO: replace this placeholder query with the real one.
-- Use logical names only: source.<catalog>.<table>, product.<product>.<output>, another model
-- in this product by file name, and dpf_as_of() for time. Declare each source or product in
-- product.yaml under `consumes`.
SELECT 1 AS placeholder_id
"""

CONTRACT_YAML = """\
# One entry per published model, named after the model file. `dpf sync` fills in the columns.
# To publish another model, add an entry for it here; models not listed stay intermediate.
outputs:
  {name}:
    description: ""
    grain: []
    columns: []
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
"""Plugin {name}. A lint rule that runs for every model inside the sql.lint gate."""

from dpf.plugins import LintContext, PluginRegistry, RuleDoc, Severity

DPF_API_VERSION = 1


def model_has_comment(ctx: LintContext):
    """Every model starts with a `--` comment saying what it computes."""
    if not ctx.model.sql.lstrip().startswith("--"):
        yield ctx.finding(
            "{upper}001",
            f"Model {{ctx.model.name}} has no leading comment",
            Severity.WARNING,
            line=1,
            hint="Start the file with a `--` comment saying what the model computes.",
        )


def register(registry: PluginRegistry, options: dict) -> None:
    registry.add_lint_rule(
        "{name}.model_has_comment",
        model_has_comment,
        RuleDoc(
            "{upper}001",
            "A model has no leading comment",
            "Models are read far more than written.",
            "Add a leading `--` comment.",
        ),
    )
'''


def _write_new(path: Path, content: str) -> None:
    if path.exists():
        raise FactoryError(f"Refusing to overwrite {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_]*$")


def _check_name(name: str) -> None:
    if not _IDENTIFIER.match(name):
        raise FactoryError(f"{name!r} must match [a-z][a-z0-9_]*")


def init_project(directory: Path, project_name: str) -> None:
    _write_new(directory / "factory.yaml", FACTORY_YAML.format(name=project_name))
    (directory / "products").mkdir(parents=True, exist_ok=True)
    (directory / "catalogs").mkdir(parents=True, exist_ok=True)
    gitignore = directory / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text("target/\n")


def new_product(products_dir: Path, name: str) -> Path:
    _check_name(name)
    directory = products_dir / name
    if directory.exists():
        raise FactoryError(f"Product {name} already exists at {directory}")
    _write_new(directory / "product.yaml", PRODUCT_YAML.format(name=name))
    _write_new(directory / "contract.yaml", CONTRACT_YAML.format(name=name))
    _write_new(directory / "models" / f"{name}.sql", MODEL_SQL)
    _write_new(directory / "docs" / "README.md", README.format(name=name))
    return directory


def new_plugin(root: Path, name: str) -> Path:
    _check_name(name)
    path = root / "plugins" / f"{name}.py"
    _write_new(path, PLUGIN.format(name=name, upper=name.upper()))
    return path
