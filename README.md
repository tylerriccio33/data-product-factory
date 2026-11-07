# Data Product Factory

`dpf` compiles data products into deployable Trino SQL bundles. A data product is SQL models, a
YAML contract, and docs. The factory checks them against each other statically, generates the SQL
to build, audit, and publish them on Trino (Iceberg tables on Starburst; SQL is parsed and
rendered with sqlglot's Trino dialect), and writes the result to `target/`.

It is built for coding agents: commands can emit JSON, exit codes are part of the interface,
and every finding has a rule ID with a documented fix ([docs/RULES.md](docs/RULES.md)).

## Why static

The deployable factory has deliberately no runtime. `dpf` never connects to a database, never runs a query, and does
not execute the checks it generates. That gives you:

- Output that is byte-identical for identical inputs. A bundle is reviewable in a pull request and
  verifiable after the fact (`dpf sync --check`).
- Checks that run in seconds with no cluster, credentials, or data.
- A clear line between what the factory proves (the SQL, contract, docs, and lineage agree) and
  what only a run can show (see [What this does not prove](#what-this-does-not-prove)).

## Install

Python 3.13 and [uv](https://docs.astral.sh/uv/):

```bash
uv sync
```

Run the CLI as `uv run dpf ...` (or activate the virtualenv and run `dpf`). Commands find the
project by looking for `factory.yaml` in the current directory or a parent.

## Quickstart

`dpf` has five commands. The one to keep running is `dpf done`: it prints a checklist of what is finished and what is left, with the exact next action, and exits 0 only when the product is complete.

| Command | Purpose |
| --- | --- |
| `dpf init NAME` | In a directory with no `factory.yaml`: set up the project and its first product `NAME`. Otherwise: add a product template. `dpf init --plugin NAME` writes a plugin. |
| `dpf lint [PRODUCT]` | Run every static, policy, and plugin gate. `--fix` autofixes style first. |
| `dpf done [PRODUCT]` | The checklist: what is finished, what is left, and `Next:` the one thing to do. Writes nothing. Also `--explain RULE`, `--lineage`, `--pii`, `--graph`, `--catalog`, `--diff`. |
| `dpf test [PRODUCT]` | Run the bundle on DuckDB against fixtures. |
| `dpf sync [PRODUCT]` | Update the contract from the SQL, then write the bundle to `target/`. |

`examples/banking` is a two-product project: `customer_intel` and `attrition_signals`, which
consumes it. Work in a copy if you want to keep the example clean; `target/` is gitignored.

```bash
cd examples/banking

uv run dpf done                        # the checklist. Exit 0 means every product is complete
uv run dpf done customer_intel --lineage customer_profile.email   # also --pii, --graph, --catalog, --diff, --explain RULE
uv run dpf lint                        # every static gate. Exit 0 means clean
uv run dpf lint --format json          # the same, for an agent
uv run dpf test customer_intel         # run the bundle on DuckDB with fixtures/
uv run dpf sync                        # contracts from SQL, bundles to target/ci/<product>/
uv run dpf sync --check                # writes nothing; exit 1 if the contract or a bundle is stale
ls target/ci/attrition_signals
```

Starting a new project:

```bash
mkdir shop && cd shop
uv run dpf init orders                 # factory.yaml, an example catalog and fixture, products/orders/ with a first model
uv run dpf done                        # Next: edit products/orders/models/orders.sql ...
# keep doing what `Next:` says until it prints `orders: done`
uv run dpf init returns                # later: another product template
uv run dpf init --plugin house         # a plugin with a working lint rule, and how to enable it
```

The Claude Code skill in `examples/banking/.claude/skills/dpf-build-product` describes the job for
an agent.

## Authoring layout

```text
factory.yaml                    environments, catalogs, plugins, artifacts, pipeline
catalogs/<catalog>.yaml         source tables: physical name, columns, key, freshness SLA
fixtures/<catalog>/<table>.csv  optional test data per source table, for `dpf test` and runtime.duckdb
plugins/                        local plugins (optional)
products/<product>/
  product.yaml                  name, version, owner, domain, description, tags, use_cases, consumes
  contract.yaml                 outputs (grain, columns, types, classification, checks) and sla
  models/*.sql                  one SELECT per file; the file name is the model name
  docs/README.md                Purpose, Grain, Usage, Limitations; SQL examples are checked
target/<env>/<product>/         generated bundles (gitignored)
```

- A model is a single `SELECT` (or query with CTEs). A model whose name matches a contract output is
  published; any other model is an intermediate table.
- `dpf sync <product>` generates `contract.yaml` from the SQL (types by
  inference, descriptions and classification by lineage) and keeps what is already written by hand.
  A type that can't be inferred is written as `UNKNOWN`: cast the expression in the SQL. It then
  writes the bundle. `--check` writes nothing and exits 1 if the contract or any bundle is stale or
  was edited by hand.
- There is no way to accept a finding: fix it. A pipeline gate can change a rule's severity in
  `factory.yaml`.
- `dpf init` fills `product.yaml`, `contract.yaml` and the README with `TODO(dpf)` text, and a new
  project gets an example catalog and fixture. Every leftover marker is an error (`DOC006`), and
  so is consuming the example catalog, so `dpf done` stays open until they are real.
- `version` is semver. It appears in the manifest, `catalog.json`, the bundle banner, and the
  README.

## Logical names

Models never contain physical table names. They use engine-independent names that parse as plain
SQL, and the compiler rewrites them per environment:

| In SQL | Means |
| --- | --- |
| `source.<catalog>.<table>` | A table in a source catalog, e.g. `source.core.customers`. Declare it under `consumes.sources` in `product.yaml` as `core.customers`. |
| `product.<product>.<output>` | A published output of another product, e.g. `product.customer_intel.customer_profile`. Declare it under `consumes.products`. |
| `<model>` | A sibling model in the same product, e.g. `account_rollup`. |
| `dpf_as_of()` | The logical clock. Rendered as the environment's `as_of` timestamp, or `current_timestamp` when `as_of: now`. Use it instead of `now()` or `current_date`. |

Physical names come from the catalog (`physical: lake.core.customers`) and the environment
(`catalog`, `schema_prefix`, `source_catalogs`). Generated schemas are `wap_<product>` (staging),
`int_<product>` (intermediate), and `prd_<product>` (published).

## The bundle

`dpf sync` writes `target/<env>/<product>/`. Every file is generated; never edit them.

| File | Contents |
| --- | --- |
| `01_setup.sql` | `CREATE SCHEMA IF NOT EXISTS` for the staging, intermediate, and published schemas. |
| `02_build.sql` | Contract-typed `CREATE OR REPLACE TABLE` and `INSERT ... SELECT` for each model, writing to staging and intermediate schemas. |
| `03_checks.sql` | Audits generated from the contract: row count, grain uniqueness, not-null, accepted values, ranges, references, freshness, custom checks. Each statement returns violating rows. A `-- @check {json}` line precedes each one. |
| `04_publish.sql` | Promotes staging to the published schema, adds table and column comments, drops staging. |
| `monitors.sql`, `monitors.json` | SLA monitors from the contract: Trino queries (one row, alert when `breached`) and a tool-neutral list with id, product, output, query, threshold, severity, owner, schedule. |
| `pii_lineage.json` | Every sensitive output column, the tagged source columns behind it, the path through models and products, direct or indirect. |
| `manifest.json` | Product, version, env, generator version, input hash, and a SHA-256 of every other file. |
| `catalog.json` | Machine-readable description of the product: outputs, columns, lineage, consumers. |
| `README.md` | Human-readable summary generated from the product. |

Artifact generators from plugins add more files (the banking example adds `05_masked_views.sql`).
The layout is write-audit-publish: run 01, 02, and 03 (every statement in 03 should return no
rows), then 04. The factory does not run any of them and does not enforce that order.

## Options

`dpf lint [PRODUCT...] [-f FORMAT] [-o FILE] [--env E] [-g GATE] [--fix]`: runs every static stage
(not `runtime.duckdb` or `review.agent`; `dpf done` runs those); report formats
(`--format`) are `text` (default), `json`, `sarif`, `junit`, `github`; `-g` runs only the named
gates; `--fix` applies sqlfluff's autofixes to the model files before linting.

`dpf test [PRODUCT] [--env E] [--json]`: runs the product and everything upstream; publishes only
if no ERROR check returns rows. See [docs/RUNTIME.md](docs/RUNTIME.md).

`dpf sync [PRODUCT...] [--env E] [--check] [--json]`: the outputs are the entries under `outputs:`
in `contract.yaml`; add an entry (empty `grain` and `columns` are fine) to publish another model.

`dpf done [PRODUCT] [--env E] [--json]`: runs every gate (not only what `dpf lint` runs) plus the
DuckDB test run, and prints items: SQL written, Contract in sync, Lint clean, Docs complete, PII
classified, SLA and monitors, Custom rules (plugin and `command` gates), Tests pass, Bundle up to
date, and Agent review (a stub, shown `[-]` and never counted). Each open item shows its findings
(file:line, rule, fix); an item held up by an earlier one says so. `Next:` is the first thing to
do. `--json` has the same items with stable ids. It writes nothing. One view per call:
`--explain RULE`, `--lineage [OUTPUT[.COLUMN]]` and `--pii [OUTPUT[.COLUMN]]` (after `PRODUCT`),
`--graph`, `--catalog [SOURCE]`, `--diff [REF]` (contract changes since a git ref, default the
merge-base with main, and the semver bump they call for: a printed suggestion only).

The environment defaults to `verify_environment` in `factory.yaml` (`ci` in the example).

The local DuckDB runtime (`uv sync --extra runtime`) can exercise a bundle against fixtures;
the bundle itself is unchanged and Trino stays the only deployment target. Read
[docs/RUNTIME.md](docs/RUNTIME.md) for what that does and does not prove.

Plugins, gates, and the pipeline are covered in [docs/PLUGINS.md](docs/PLUGINS.md). Every rule and
built-in gate is listed in [docs/RULES.md](docs/RULES.md). Agent instructions are in
[AGENTS.md](AGENTS.md).

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Clean: every gate that ran passed (`dpf done`: every product complete). |
| 1 | Findings to fix: a gate failed or errored, a load problem exists, or `sync --check` found something stale. |
| 2 | Usage or configuration error: no `factory.yaml`, unknown product or environment, invalid config or plugin. Printed as `error: ...` on stderr. |
| 4 | `dpf test` only: every check ran and an ERROR-severity check returned rows, so nothing was published. |

## What this does not prove

Nothing has executed. A passing `dpf lint` is a claim about the text of the product, not about
data.

- **The SQL has not been run on Trino.** sqlglot parsing the generated SQL as Trino is not Trino
  accepting it. Function availability, type coercions, and connector support (for example Iceberg
  `CREATE OR REPLACE TABLE`, partitioning transforms, or `COMMENT`) are checked by nobody until a
  real cluster runs the bundle.
- **Data quality is only checked if someone runs `03_checks.sql`.** The factory generates the audits
  and verifies each contract guarantee has one. It does not run them, and nothing stops
  `04_publish.sql` from being run after skipping them.
- **Business logic correctness is not proven.** The factory checks mechanics: types, grain,
  lineage, docs. Whether a metric means what its name says is not computable. The `review.agent`
  gate is a stub: it is registered so a pipeline can name it, and it reports that no review ran.
- **Manifests detect drift and accidental edits, not forgery.** A manifest is unsigned JSON with
  content hashes. Someone who deliberately rewrites it consistently can produce files that verify.

Static analysis is also conservative: a type or grain that can't be proven is a finding, even if it
is true at runtime.

## Development

```bash
uv run pytest
uv run ruff check .
uv run ruff format .
uv run pyrefly check
```
