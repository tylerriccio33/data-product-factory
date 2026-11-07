"""Generators for new projects, products, and plugins."""

from __future__ import annotations

import re
from pathlib import Path

from dpf.errors import FactoryError

# Every placeholder the scaffold leaves in product.yaml, contract.yaml, the README and the example
# catalog carries this marker. The `docs.coverage` gate reports each one (DOC006), so real prose
# that merely contains the word TODO is never mistaken for a placeholder.
PLACEHOLDER = "TODO(dpf)"

EXAMPLE_CATALOG = "example"
EXAMPLE_TABLE = "orders"

FACTORY_YAML = """\
name: {name}
# Source catalogs: each lists source tables and their physical Trino names.
catalogs:
  example: {{adapter: yaml, path: catalogs/example.yaml}}
environments:
  ci:
    catalog: lake_ci
    as_of: "2025-01-01T00:00:00"
  prod:
    catalog: lake
"""

CATALOG_YAML = """\
# TODO(dpf) This is an example source catalog. Replace it with the real one, then delete this note.
# One entry per source table under `tables`. Models read a table as source.<catalog>.<table>, here
# source.example.orders, and list it in product.yaml under consumes.sources as example.orders.
#   physical:        the real three-part Trino name
#   primary_key:     the columns that identify a row
#   freshness_sla:   how stale the table may get (30m, 6h, 1d)
#   columns:         name, Trino type, description; nullable: false when always present;
#                    tags: [pii] or [restricted] on sensitive columns
# Test data for `dpf test` is the CSV at fixtures/<catalog>/<table>.csv, here
# fixtures/example/orders.csv. Its header row names the columns below.
tables:
  orders:
    physical: lake.example.orders
    description: One row per customer order.
    primary_key: [order_id]
    freshness_sla: 6h
    columns:
      - {name: order_id, type: BIGINT, nullable: false, description: Order identifier.}
      - {name: customer_id, type: BIGINT, nullable: false, description: Customer who ordered.}
      - {name: amount, type: "DECIMAL(18, 2)", nullable: false, description: Order total.}
"""

FIXTURE_CSV = "order_id,customer_id,amount\n1,10,5.00\n2,10,7.50\n3,11,3.25\n"

PRODUCT_YAML = """\
name: {name}
version: 0.1.0
owner: TODO(dpf) team@example.com
domain: TODO(dpf) the business domain, such as retail
description: TODO(dpf) one paragraph on what this product is and who it serves.
use_cases:
  - name: TODO(dpf) first use case
    consumer: TODO(dpf) who uses it
    description: TODO(dpf) what they do with it
  - name: TODO(dpf) second use case
    consumer: TODO(dpf) who uses it
    description: TODO(dpf) what they do with it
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
-- Example, reading the scaffolded catalog (declare `sources: [example.orders]` in product.yaml):
--   SELECT customer_id, COUNT(*) AS order_count FROM source.example.orders GROUP BY customer_id
SELECT 1 AS placeholder_id
"""

CONTRACT_YAML = """\
# One entry per published model, named after the model file. `dpf sync` fills in the columns.
# To publish another model, add an entry for it here; models not listed stay intermediate.
outputs:
  {name}:
    description: "TODO(dpf) what this output holds and who reads it."
    grain: []
    columns: []
sla:
  freshness: 30h
  schedule: 6h
"""

README = """\
# {name}

## Purpose

TODO(dpf) What this product is for.

## Grain

TODO(dpf) What one row is.

## Usage

TODO(dpf) How to query it, with an example.

## Limitations

TODO(dpf) What it does not cover.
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
    _write_new(directory / "catalogs" / f"{EXAMPLE_CATALOG}.yaml", CATALOG_YAML)
    _write_new(directory / "fixtures" / EXAMPLE_CATALOG / f"{EXAMPLE_TABLE}.csv", FIXTURE_CSV)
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
