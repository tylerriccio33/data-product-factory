---
name: dpf-build-product
description: Use when creating a new data product or changing an existing one in a dpf factory project (adding or editing models, contract, docs, or product.yaml), until `dpf done` exits 0.
---

# Build or change a data product

Run all commands from the factory project root (the directory with `factory.yaml`) as
`uv run dpf ...`. Nothing here connects to a database; you are editing text that the factory
checks statically.

## New product

1. `dpf init <name>` (name is `[a-z][a-z0-9_]*`). It creates `products/<name>/` with
   `product.yaml`, `contract.yaml` (output `<name>`), `docs/README.md`, and a placeholder
   `models/<name>.sql`.
2. Run `dpf done` and do what its `Next:` line says; repeat. The rest of this page is the detail.
3. Edit `product.yaml`: owner, domain, description, tags, at least 2 real `use_cases`, and
   `consumes`: sources as `<catalog>.<table>` (see `catalogs/<catalog>.yaml`), products by name.

## Change or write models

1. Look at inputs: the table in `catalogs/<catalog>.yaml`, and an upstream product's `contract.yaml`.
2. Write one SELECT per file in `models/`. Logical names only:
   - `source.<catalog>.<table>` for catalog tables
   - `product.<product>.<output>` for other products
   - a bare model name for a sibling model
   - `dpf_as_of()` for the current time. Never `now()`, `current_date`, or `random()`.
3. A model named like a contract output is published; other models are intermediates.
4. Avoid `SELECT *` in published models, implicit joins, `= NULL`, and integer division. Cast
   aggregates to a concrete type, e.g. `CAST(SUM(x) AS DECIMAL(18, 2))`, or the contract type
   will be `UNKNOWN`.

## Contract

1. `dpf sync <product>`. It writes types, grain, nullability, and descriptions and
   classifications inherited through lineage, and keeps anything already written by hand. Run it
   again after every SQL change. It also writes the bundle to `target/`. To publish another model,
   add an entry for it under `outputs:` in `contract.yaml` first (`grain: []`, `columns: []`).
2. By hand, in `contract.yaml`: the output `description`, every column `description` (15+
   characters, say what it means and its units or edge cases), `classification` where lineage
   can't know it, `checks` (`accepted_values`, `range`, `references`), custom checks, `min_rows`,
   `table` layout, and `sla` (`freshness` must be at least the build `schedule`).
3. Don't weaken a classification that lineage raised (`LINEAGE001`). If a derived column is
   genuinely safe, that needs a waiver approved by a named owner; ask the user.

## Docs

`docs/README.md` needs `Purpose`, `Grain`, `Usage`, and `Limitations` sections. Mention only
columns that exist. SQL examples must use `product.<product>.<output>` names and resolve against
the contract.

## Verify

1. `dpf done --json`. Do what `next` says; `dpf done --explain RULE` explains a rule, and `dpf lint
   --fix` autofixes style. Repeat until exit 0. It runs every gate, `dpf test` (DuckDB against
   `fixtures/`), and the bundle check. Do not edit anything in `target/`.
2. `dpf test <product>` shows sample rows for a failed check (exit 4 means an ERROR check returned
   rows). `dpf done <product> --diff` suggests the version bump for a contract change.

## Waivers

Only with the user's agreement. `products/<product>/waivers.yaml` entries need `rule`, `owner`,
`reason` (15+ characters), `expires` (YYYY-MM-DD), and optionally `match` (substring of the
message). Prefer fixing the finding.

## Report

State what changed, the result of `dpf done`, and that nothing was executed on Trino and no data
was checked.
