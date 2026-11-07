# Data Product Factory

`dpf` compiles data products into deployable Trino SQL bundles. A data product is SQL models, a
YAML contract, and docs. The factory checks them against each other statically, generates the SQL
to build, audit, and publish them on Trino (Iceberg tables on Starburst; SQL is parsed and
rendered with sqlglot's Trino dialect), and writes the result to `target/`.

It is built for coding agents: every command can emit JSON, exit codes are part of the interface,
and every finding has a rule ID with a documented fix (`dpf explain RULE`).

## Why static

The deployable factory has deliberately no runtime. `dpf` never connects to a database, never runs a query, and does
not execute the checks it generates. That gives you:

- Output that is byte-identical for identical inputs. A bundle is reviewable in a pull request and
  verifiable after the fact (`dpf compile --check`).
- Checks that run in seconds with no cluster, credentials, or data.
- A clear line between what the factory proves (the SQL, contract, docs, and lineage agree) and
  what only a run can show (see [What this does not prove](#what-this-does-not-prove)).

Judgement that can't be computed, such as whether a metric means what its name says, comes from an
outside coding agent. The factory hands the agent a hashed packet and verifies the verdict it
writes back; it never makes the judgement itself.

## Install

Python 3.13 and [uv](https://docs.astral.sh/uv/):

```bash
uv sync
```

Run the CLI as `uv run dpf ...` (or activate the virtualenv and run `dpf`). Commands find the
project by looking for `factory.yaml` in the current directory or a parent.

## Quickstart (5 minutes)

`examples/banking` is a two-product project: `customer_intel` and `attrition_signals`, which
consumes it. Work in a copy if you want to keep the example clean; `target/` and `.dpf/` are
gitignored.

```bash
cd examples/banking

uv run dpf graph                       # products in build order, with upstreams and consumers
uv run dpf catalog show core.customers # a source table and its columns
uv run dpf check                       # every static gate, no reviews. Exit 0 means proven so far.
uv run dpf check --format json         # the same, for an agent
uv run dpf explain LINEAGE001          # what a rule means and how to fix it
uv run dpf lineage customer_intel customer_profile.age_band

uv run dpf compile                     # writes target/ci/<product>/
uv run dpf compile --check             # fails if bundles on disk are stale or were edited
ls target/ci/attrition_signals

uv run dpf verify                      # the full pipeline, including agent reviews
```

`dpf verify` on a fresh checkout exits `3`: everything static passes, and it is waiting on the
`semantic` review of each product. The output ends with the commands to run:

```text
Result: WAITING ON REVIEW
Next:
  customer_intel/review.semantic: dpf review packet customer_intel --step semantic  # then write ...
```

Reviews are done by an outside coding agent, in a fresh session:

```bash
uv run dpf review packet attrition_signals --step semantic   # writes .dpf/reviews/<product>/<step>.packet.json
# the agent reads the packet and writes products/attrition_signals/reviews/semantic.verdict.json
uv run dpf review status attrition_signals                   # missing, stale, failed, or valid
```

The Claude Code skills in `examples/banking/.claude/skills/` describe both jobs for an agent:
`dpf-build-product` and `dpf-review`. When every review passes, `dpf verify` exits 0, and
`dpf release <product>` cuts an immutable release (needed for any environment with
`require_release: true`, such as `prod` in the example).

To start a new project: `dpf init DIR --name NAME`, then `dpf new product NAME`. See the
[known issue](#known-issues) about the generated `factory.yaml`.

## Authoring layout

```text
factory.yaml                    environments, catalogs, plugins, artifacts, pipeline
catalogs/<catalog>.yaml         source tables: physical name, columns, key, freshness SLA
fixtures/<catalog>/<table>.csv  optional test data per source table, for `dpf run` and runtime.duckdb
plugins/                        local plugins (optional)
products/<product>/
  product.yaml                  name, version, owner, domain, description, tags, use_cases, consumes
  contract.yaml                 outputs (grain, columns, types, classification, checks) and sla
  models/*.sql                  one SELECT per file; the file name is the model name
  docs/README.md                Purpose, Grain, Usage, Limitations; SQL examples are checked
  waivers.yaml                  optional: accepted findings, each with owner, reason, expiry
  reviews/<rubric>.verdict.json agent verdicts (written by the reviewing agent)
releases/<product>/<version>/   immutable releases (created by `dpf release`)
.dpf/                           evidence, review packets (gitignored)
target/<env>/<product>/         generated bundles (gitignored)
```

- A model is a single `SELECT` (or query with CTEs). A model whose name matches a contract output is
  published; any other model is an intermediate table.
- `dpf contract sync <product> --output <model> --write` generates `contract.yaml` from the SQL
  (types by inference, descriptions and classification by lineage) and keeps what is already
  written by hand. Without `--write` it prints a diff and exits 1 if it differs. A type that can't
  be inferred is written as `UNKNOWN`: cast the expression in the SQL.
- Waivers: `rule`, `reason` (15+ characters), `owner`, `expires`, optional `match` (a substring of
  the finding's message). Expired waivers are errors (`WAIVER001`); unused ones warn (`WAIVER002`, only reported by `dpf verify`).
- `version` is semver. `contract.semver` requires the bump to be at least what the contract diff
  needs, relative to the latest earlier release.

## Logical names

Models never contain physical table names. They use engine-independent names that parse as plain
SQL, and the compiler rewrites them per environment:

| In SQL | Means |
| --- | --- |
| `source.<catalog>.<table>` | A table in a source catalog, e.g. `source.core.customers`. Declare it under `consumes.sources` in `product.yaml` as `core.customers`. |
| `product.<product>.<output>` | A published output of another product, e.g. `product.customer_intel.customer_profile`. Declare it under `consumes.products` with a `major` version. |
| `<model>` | A sibling model in the same product, e.g. `account_rollup`. |
| `dpf_as_of()` | The logical clock. Rendered as the environment's `as_of` timestamp, or `current_timestamp` when `as_of: now`. Use it instead of `now()` or `current_date`. |

Physical names come from the catalog (`physical: lake.core.customers`) and the environment
(`catalog`, `schema_prefix`, `source_catalogs`). Generated schemas are `wap_<product>` (staging),
`int_<product>` (intermediate), and `prd_<product>` (published).

## The bundle

`dpf compile` writes `target/<env>/<product>/`. Every file is generated; never edit them.

| File | Contents |
| --- | --- |
| `01_setup.sql` | `CREATE SCHEMA IF NOT EXISTS` for the staging, intermediate, and published schemas. |
| `02_build.sql` | Contract-typed `CREATE OR REPLACE TABLE` and `INSERT ... SELECT` for each model, writing to staging and intermediate schemas. |
| `03_checks.sql` | Audits generated from the contract: row count, grain uniqueness, not-null, accepted values, ranges, references, freshness, custom checks. Each statement returns violating rows. A `-- @check {json}` line precedes each one. |
| `04_publish.sql` | Promotes staging to the published schema, adds table and column comments, drops staging. |
| `monitors.sql`, `monitors.json` | SLA monitors from the contract: Trino queries (one row, alert when `breached`) and a tool-neutral list with id, product, output, query, threshold, severity, owner, schedule. |
| `pii_lineage.json` | Every sensitive output column, the tagged source columns behind it, the path through models and products, direct or indirect, and any waiver. |
| `manifest.json` | Product, version, env, generator version, input hash, and a SHA-256 of every other file. |
| `catalog.json` | Machine-readable description of the product: outputs, columns, lineage, consumers. |
| `README.md` | Human-readable summary generated from the product. |

Artifact generators from plugins add more files (the banking example adds `05_masked_views.sql`).
The layout is write-audit-publish: run 01, 02, and 03 (every statement in 03 should return no
rows), then 04. The factory does not run any of them and does not enforce that order.

## Commands

| Command | Purpose |
| --- | --- |
| `dpf init [DIR] --name NAME` | Create `factory.yaml`, `products/`, `catalogs/`, `.gitignore`. |
| `dpf new product NAME` | Scaffold `product.yaml`, `contract.yaml`, `docs/README.md`, `models/`. |
| `dpf check [PRODUCTS] [-f FORMAT] [-o FILE] [--env E] [-g GATE]` | Fast inner loop: the `fast` profile, no reviews. |
| `dpf verify [PRODUCTS] [-f FORMAT] [-o FILE] [--env E]` | Full pipeline including reviews. Records evidence in `.dpf/evidence/`. |
| `dpf run PRODUCT [--env E] [--engine duckdb] [--json]` | Optional local test runtime: run the bundle on DuckDB with `fixtures/`; publish only if no ERROR check returns rows. See [docs/RUNTIME.md](docs/RUNTIME.md). |
| `dpf compile [PRODUCTS] [--env E] [--check] [--json]` | Write bundles. `--check` verifies existing bundles instead. |
| `dpf fmt [PRODUCTS]` | Autofix sqlfluff style findings (`sql.fluff`) in model files. |
| `dpf contract sync PRODUCT [--output MODEL]... [--write]` | Generate `contract.yaml` from the SQL. |
| `dpf contract diff PRODUCT [--json]` | Compare the contract with the latest earlier release and show the required bump. |
| `dpf lineage PRODUCT [OUTPUT[.COLUMN]] [--json] [--pii]` | Column-level lineage to source tables and upstream products. `--pii` shows where tagged source columns went and how they are classified. |
| `dpf graph [--json]` | Products in build order. |
| `dpf catalog show [CATALOG[.TABLE]] [--json]` | List source tables or show one table's columns. |
| `dpf explain RULE` | Summary and fix for a rule ID. |
| `dpf review packet PRODUCT --step RUBRIC [--out FILE]` | Write the hashed review packet. |
| `dpf review status [PRODUCTS] [--json]` | Which verdicts are missing, stale, failed, or valid. |
| `dpf prove PRODUCT [--env E]` | Check recorded evidence against current inputs, without re-running gates. |
| `dpf release PRODUCT [--env E]` | Cut an immutable release into `releases/`, if the full pipeline passes. |
| `dpf plugins list [--json]` | Gates, rules, adapters, artifacts, rubrics, reporters, and the pipeline. |
| `dpf plugins new NAME` | Scaffold `plugins/NAME.py`. |
| `dpf ci github` | Write `.github/workflows/data-products.yml` (SARIF upload). |

Report formats (`--format`): `text` (default), `json`, `sarif`, `junit`, `github`. The environment
defaults to `verify_environment` in `factory.yaml` (`ci` in the example); `compile --env prod`
requires a release of each product.

An optional local DuckDB runtime (`uv sync --extra runtime`) can exercise a bundle against fixtures;
the bundle itself is unchanged and Trino stays the only deployment target. Read
[docs/RUNTIME.md](docs/RUNTIME.md) for what that does and does not prove.

Plugins, gates, and the pipeline are covered in [docs/PLUGINS.md](docs/PLUGINS.md). Every rule and
built-in gate is listed in [docs/RULES.md](docs/RULES.md). Agent instructions are in
[AGENTS.md](AGENTS.md).

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Proven: every gate that ran passed. |
| 1 | Findings to fix: a gate failed or errored, a load problem exists, or a command found a difference (`contract sync` diff, stale bundle, invalid evidence). |
| 2 | Usage or configuration error: no `factory.yaml`, unknown product, rule, step, or environment, invalid config or plugin. Printed as `error: ...` on stderr. |
| 3 | Waiting only on a review. Nothing is wrong; run the commands under `Next:` / `next_actions`. |
| 4 | `dpf run` only: every check ran and an ERROR-severity check returned rows, so nothing was published. |

If any gate failed, the exit is 1 even when other gates are waiting.

## What this does not prove

Nothing has executed. A passing `dpf verify` is a claim about the text of the product, not about
data.

- **The SQL has not been run on Trino.** sqlglot parsing the generated SQL as Trino is not Trino
  accepting it. Function availability, type coercions, and connector support (for example Iceberg
  `CREATE OR REPLACE TABLE`, partitioning transforms, or `COMMENT`) are checked by nobody until a
  real cluster runs the bundle.
- **Data quality is only checked if someone runs `03_checks.sql`.** The factory generates the audits
  and verifies each contract guarantee has one. It does not run them, and nothing stops
  `04_publish.sql` from being run after skipping them.
- **Business logic correctness rests on the agent reviews.** The factory verifies that a verdict is
  about these exact inputs, answers every criterion, and quotes real lines. It cannot verify that
  the reviewer was right, or that the reviewer was independent beyond having a different session ID.
- **Evidence hashes detect drift and accidental edits, not forgery.** Evidence, verdicts, and
  manifests are unsigned JSON with content hashes. Someone who deliberately rewrites them
  consistently can produce files that verify.

Static analysis is also conservative: a type or grain that can't be proven is a finding, even if it
is true at runtime.

## Development

```bash
uv run pytest
uv run ruff check .
uv run ruff format .
uv run pyrefly check
```
