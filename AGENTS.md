# AGENTS.md

Instructions for coding agents. `README.md` has the overview; `docs/PLUGINS.md` and `docs/RULES.md`
have details.

## What this repo is

`dpf` is a static compiler for data products (SQL models, YAML contract, docs) into Trino SQL
bundles. Nothing in the factory connects to a database. The one exception is the optional, test-only DuckDB runtime (`dpf test`, gate `runtime.duckdb`, `docs/RUNTIME.md`): it derives DuckDB SQL from the bundle at run time and never changes the bundle. Do not add other runtimes or deployment targets.
Run it with `uv run dpf ...`.

## Working in a factory project (examples/banking, or any dir with factory.yaml)

Inner loop:

1. `uv run dpf done`. Read the `Next:` line first: the one thing to do. Each item is `[x]` done,
   `[ ]` open or blocked, or `[-]` a stub; an open item lists its findings (file:line, rule, fix).
   Exit 0 means complete. Output is text only.
2. Look up any rule you don't understand with `dpf done --explain RULE` (or `docs/RULES.md`).
3. Do what `Next:` says (edit the file, run the command), then run `dpf done` again. `dpf lint`
   gives the raw gate results when you need them. A `blocked` item is waiting on
   the one it names. `[-] Agent review` is a stub: it has not run, and is never a pass.
4. Other views: `dpf done PRODUCT --lineage [OUTPUT[.COLUMN]]`, `--pii`, `--graph`,
   `--catalog [SOURCE]`, `--diff [REF]` (suggested semver bump from the contract change).

Authoring a product:

1. `dpf init <p>` creates `models/<p>.sql` (a placeholder) and a `contract.yaml` with output `<p>`;
   in a new project it also writes an example source catalog `example.orders` and its fixture.
   Write the model SELECT in `products/<p>/models/<name>.sql`. Use logical names only:
   `source.<catalog>.<table>`, `product.<product>.<output>`, sibling model names, `dpf_as_of()` for
   time. Declare every source and product in `product.yaml` `consumes`.
2. `uv run dpf sync <p>`. To publish another model, add an entry for it under `outputs:` in
   `contract.yaml` (`grain: []`, `columns: []`) and sync. If a column type comes out `UNKNOWN`,
   cast the expression in the SQL and sync again.
3. Fill in every `description` (15+ characters), grain, classification, checks, and the output
   description in `contract.yaml`. Keep `docs/README.md` current (Purpose, Grain, Usage,
   Limitations; every column mentioned must exist; SQL examples must resolve).
4. `uv run dpf done` until it exits 0 (it runs `dpf test` on DuckDB with fixtures and checks the
   bundle is current).

Rules:

- Never edit generated bundles under `target/`. Change the source and run `dpf sync`.
- There is no way to accept a finding: fix it. If a rule is wrong for the product, tell the user.
- Replace every `TODO(dpf)` the scaffold left (product.yaml, contract.yaml, the README, and the
  example catalog at `catalogs/example.yaml` with its fixture); each is a `DOC006` error.
- Don't silence a rule with `severity:` in `factory.yaml` to get a green run.
- Exit codes: 0 clean, 1 findings to fix, 2 usage or config error (read the `error:` line),
  4 (`dpf test` only) a check failed so nothing was published.
- Exit codes of `dpf done`: 0 complete, 1 something is open, 2 usage or config error.
- Passing means the text is consistent, not that the SQL works on Trino or the data is right.
  Say that when reporting.

## Working on dpf itself

- Source in `src/dpf`, tests in `tests/`. Python 3.13, line length 100.
- Run before finishing:

```bash
uv run pytest
uv run ruff check .
uv run ruff format .
uv run pyrefly check
```

- Every check is a plugin. Built-ins live in `src/dpf/plugins/builtin/<name>.py`, each with
  `register(registry, options)`, and all are always on. To add one: write the module and add its
  name to `BUILTINS` in `src/dpf/plugins/builtin/__init__.py` (and to `PUBLIC_ONLY` if it imports
  only `dpf.plugins`). Its rule docs go in the same module. There is no pipeline config to edit.
- Plugin API changes: `API_VERSION` in `src/dpf/plugins/api.py`; the public surface is
  `dpf.plugins.__all__`.
- New rules need a `RuleDoc` (with a fix) in their plugin and a row in `docs/RULES.md`.
- Behaviour must stay deterministic: same inputs, byte-identical bundle.
