---
name: dpf-build-product
description: Use when creating a new data product or changing an existing one in a dpf factory project (adding or editing models, contract, docs, or product.yaml), until `dpf check` passes.
---

# Build or change a data product

Run all commands from the factory project root (the directory with `factory.yaml`) as
`uv run dpf ...`. Nothing here connects to a database; you are editing text that the factory
checks statically.

## New product

1. `dpf new product <name>` (name is `[a-z][a-z0-9_]*`). It creates `products/<name>/` with
   `product.yaml`, `contract.yaml`, `docs/README.md`, `models/`.
2. Edit `product.yaml`: owner, domain, description, tags, at least 2 real `use_cases`, and
   `consumes`: sources as `<catalog>.<table>` (see `dpf catalog show`), products as
   `{product: <name>, major: <N>}`.

## Change or write models

1. Look at inputs: `dpf catalog show <catalog>.<table>`, and an upstream product's `contract.yaml`.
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

1. `dpf contract sync <product> --output <model> [--output <model2>] --write`. It writes types,
   grain, nullability, and descriptions and classifications inherited through lineage, and keeps
   anything already written by hand. Run it again after every SQL change; without `--write` it
   shows the diff.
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

1. `dpf check --format json`. Fix findings by `rule`; `dpf explain <RULE>` gives the fix. Re-run
   until exit 0.
2. `dpf compile` then `dpf compile --check`. Do not edit anything in `target/`.
3. Changing a released product's contract: `dpf contract diff <product>` shows the required bump.
   Bump `version` in `product.yaml` (major for breaking changes). Never edit `releases/`.
4. If reviews are configured, `dpf verify` exits 3 until verdicts exist. Tell the user a review is
   needed and give the `dpf review packet ...` command. Do not review your own work: the review
   must be done by a fresh session with the `dpf-review` skill.

## Waivers

Only with the user's agreement. `products/<product>/waivers.yaml` entries need `rule`, `owner`,
`reason` (15+ characters), `expires` (YYYY-MM-DD), and optionally `match` (substring of the
message). Prefer fixing the finding.

## Report

State what changed, the result of `dpf check`, and that nothing was executed on Trino and no data
was checked.
