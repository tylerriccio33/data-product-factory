# AGENTS.md

Instructions for coding agents. `README.md` has the overview; `docs/PLUGINS.md` and `docs/RULES.md`
have details.

## What this repo is

`dpf` is a static compiler for data products (SQL models, YAML contract, docs) into Trino SQL
bundles. Nothing in the factory connects to a database. The one exception is the optional, test-only DuckDB runtime (`dpf run`, gate `runtime.duckdb`, `docs/RUNTIME.md`): it derives DuckDB SQL from the bundle at run time and never changes the bundle. Do not add other runtimes or deployment targets.
Run it with `uv run dpf ...`.

## Working in a factory project (examples/banking, or any dir with factory.yaml)

Inner loop:

1. `uv run dpf check --format json`. Read `results[].findings[]` (`rule`, `message`, `file`, `line`,
   `hint`). Exit 0 means every static gate passed.
2. `uv run dpf explain RULE` for any rule you don't understand.
3. Fix the source (SQL, contract, docs, product.yaml). Repeat. Use `dpf check PRODUCT` to scope.

Authoring a product:

1. Write the model SELECT in `products/<p>/models/<name>.sql`. Use logical names only:
   `source.<catalog>.<table>`, `product.<product>.<output>`, sibling model names, `dpf_as_of()` for
   time. Declare every source and product in `product.yaml` `consumes`.
2. `uv run dpf contract sync <p> --output <model> --write`. If a column type comes out `UNKNOWN`,
   cast the expression in the SQL and sync again.
3. Fill in every `description` (15+ characters), grain, classification, checks, and the output
   description in `contract.yaml`. Keep `docs/README.md` current (Purpose, Grain, Usage,
   Limitations; every column mentioned must exist; SQL examples must resolve).
4. `uv run dpf check`. Then `uv run dpf compile` and `uv run dpf compile --check`.
5. For the full pipeline run `uv run dpf verify`. Exit 3 means only reviews are pending: this is not
   a failure. Follow the `next_actions`. Do not write verdicts for work you authored; see the
   `dpf-review` skill, which must run in a fresh session.

Rules:

- Never edit generated bundles under `target/`, and never hand-edit `.dpf/`. Change the source and
  recompile.
- Never edit `releases/`. Released versions are immutable; bump `version` in `product.yaml` instead.
- Never edit a verdict you did not write, or fabricate a review. A verdict is bound to a packet
  hash and goes stale when anything it covers changes.
- A waiver in `products/<p>/waivers.yaml` needs `rule`, `owner`, `reason` (15+ characters), and
  `expires`. Add one only when the finding is accepted by the named owner, and say so to the user.
  Prefer fixing the finding. Expired waivers are errors.
- Don't silence a rule with `severity` or `allow_failure` in `factory.yaml` to get a green run.
- Exit codes: 0 proven, 1 findings to fix, 2 usage or config error (read the `error:` line),
  3 waiting only on a review, 4 (`dpf run` only) a check failed so nothing was published.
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

- Plugin API changes: `DPF_API_VERSION` / `API_VERSION` in `src/dpf/plugins/api.py`. Bump a gate's
  `version` when its logic changes, so cached results and old evidence go stale.
- New rules need a `RuleDoc` (with a fix) so `dpf explain` works, and a row in `docs/RULES.md`.
- Behaviour must stay deterministic: same inputs, byte-identical bundle.
