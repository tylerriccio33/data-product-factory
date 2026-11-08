# Local test runtime (DuckDB)

`dpf test [PRODUCT]` and the `runtime.duckdb` gate run (`dpf lint` skips the gate; `dpf done` runs it as its "Tests pass" item) a product's compiled Trino bundle on an
in-memory DuckDB, against small fixture files. It is a test aid. Trino stays the only deployment
target, the bundle on disk is never changed, and DuckDB SQL is never written into it: each
statement is transpiled with sqlglot at run time and thrown away.

```bash
uv sync --extra runtime                 # duckdb is optional; the static factory works without it
uv run dpf test attrition_signals       # runs customer_intel first, then attrition_signals
```

## What a run does

1. Loads a fixture for every source table in the product's closure (typed from the catalog).
2. For the product and each upstream product, in dependency order: `01_setup.sql`, `02_build.sql`,
   then **every** check in `03_checks.sql`, then `04_publish.sql` **only if** no ERROR-severity
   check returned rows. A failed check never stops the other checks from running, so you see all
   failures at once. WARNING-severity checks are reported and do not block.
3. If an upstream product does not publish, downstream products are not run (`RUNTIME007`).

Exit codes: `0` published, `1` could not run faithfully (missing or invalid fixtures, a statement
that cannot be transpiled or fails), `2` usage error or duckdb not installed, `4` ran completely
but an ERROR check returned rows, so nothing was published.

## Fixtures

One CSV per source table at `fixtures/<catalog>/<table>.csv` (change the root with `fixtures_dir`
in `factory.yaml`). Sources are shared between products, so fixtures live with the catalogs.
`dpf init` in a new project writes `fixtures/example/orders.csv` for its example catalog.

- The header names catalog columns; omitted columns are NULL; unknown columns are an error.
- An empty cell is NULL. A single space is a blank string.
- Values are cast to the catalog's column type. NULL in a column the catalog declares
  `nullable: false` is rejected (`RUNTIME005`).
- Upstream products need no fixture: they are built from their own sources and published first.

A source in the closure with no fixture is `RUNTIME002`, never an empty-table pass.

Write fixtures that include the uncomfortable cases: a closed customer who still owns an open
account, a blank customer reference, a customer with no accounts, a pending or reversed
transaction. The demo's fixtures found a real defect this way: `product_holdings` kept accounts of
customers excluded from `customer_profile`, so its `references` check failed.

## Transpiling

Trino bundle statements are parsed as Trino and rendered for DuckDB with sqlglot's
`unsupported_level=RAISE`, so a construct with no faithful DuckDB form is an error, not a guess.
Three-part names work because each environment catalog (and each redirected source catalog) is
attached as an empty in-memory database. Applied, and reported as `approximations` in the output:

- Iceberg table properties (`format`, `partitioning`, `sorted_by`) are dropped: they change how
  data is laid out, not which rows or values result.

Anything else that cannot be transpiled, or fails in DuckDB, is `RUNTIME003` (setup, build,
publish) or `RUNTIME006` (a check, which then counts as failed). Nothing is skipped as a pass.

## What a DuckDB pass proves, and what it does not

A pass proves: the models and generated checks run end to end without error on at least these
rows, every contract guarantee that has a generated check held for these fixtures, and the
write-audit-publish ordering works. A failure is real evidence about the product's logic, since
the fixtures can contain anything you choose.

A pass does not prove:

- **It works on Trino.** DuckDB and Trino differ. DuckDB is more permissive: it implicitly casts
  between types where Trino refuses (so a type mismatch in an `INSERT` can pass here and fail
  there: for example a VARCHAR literal inserted into an INTEGER column is accepted), and accepts
  some ungrouped columns. Integer `/` is floating point in DuckDB; sqlglot adds a truncation only
  when it can see both operands are integers, so an expression of unknown type can differ (rule
  `TRINO001` lints this statically). Function edge cases (`TRY_CAST`, `date_diff` and `date_add`
  boundaries), decimal overflow, timestamp precision above microseconds, collation and NULL
  ordering can also differ.
- **The Iceberg layout is right.** Partitioning, sorting, and file format are dropped. Table
  `COMMENT`s are applied, but connector support for them on Starburst is not tested.
- **The data is right.** Fixtures are small and written by hand. They exercise logic; they say
  nothing about production volumes, skew, late data, or real value ranges.
- **Freshness is real.** The freshness check compares fixture timestamps with the pinned `as_of`.
  Environments with `as_of: now` use the wall clock.
- **Cross-catalog behaviour.** Everything runs in one process with in-memory catalogs, not
  separate metastores, permissions, or concurrent writers.

Treat a DuckDB pass as "the logic and checks are sound on representative rows", not as a release
signal. Run the bundle on a real Trino cluster before relying on it.

## Snapshots

`products/<product>/snapshots/<output>.csv` holds what the DuckDB run on the fixtures publishes, one
file per output. It is an expected target for regressions, not proof about Trino. A run that
published is compared with them in the same DuckDB session, so `dpf test` exits 1 and `dpf done`
opens "Snapshots match" on `SNAP001` (differs; shows a few missing and extra rows) or `SNAP002` (no
snapshot). Write or refresh them with `dpf test --update-snapshots`, review the CSVs, and commit.

Fixtures should be a small sample of dev. Format: a header row, then rows sorted by their text; NULL
is `\N`; booleans `true`/`false`; DECIMAL keeps its scale (`12.50`); timestamps `YYYY-MM-DD HH:MM:SS`;
floats have 10 significant digits. Time-dependent SQL must use `dpf_as_of()` (fixed per
environment through `as_of`); `now()` would make snapshots flaky.
