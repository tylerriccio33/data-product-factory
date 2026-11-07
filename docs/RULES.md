# Rules and gates

Every finding carries a rule ID. `dpf explain RULE` prints the summary and fix for any rule that has
documentation (plugins add their own). This page lists the built-in rules, taken from `RULE_DOCS`
in `src/dpf/gates/lint_rules.py`, and the built-in gates from `dpf plugins list`.

The "Emitted by" column is derived from the rule prefix and the gate sources. Severity can change
per pipeline gate (`severity: {RULE: warning}`), and a waiver can silence a rule on one product.

## Gates

| Gate | Kind | Summary |
| --- | --- | --- |
| codegen.verify | deterministic | The bundle is reproducible, valid Trino, stays in its footprint, and is complete |
| command | external | Run any external tool as a gate, reading dpf JSON, SARIF, or an exit code |
| contract.consumers | deterministic | Downstream products still resolve against this contract, and pin its major version |
| contract.immutable | deterministic | A version that was already released cannot change |
| contract.schema | deterministic | Each model statically produces exactly the contracted columns and provable types |
| contract.semver | deterministic | The version bump is at least as large as the contract diff requires |
| docs.coverage | deterministic | Every output and column is documented, and the README is complete and not stale |
| docs.examples | deterministic | Every SQL example in the README resolves against the contracts, so docs can't rot |
| grain.proof | deterministic | Statically prove each output's grain from GROUP BYs, keys, and to-one joins |
| lineage.policy | deterministic | Column-level lineage proves sensitive data is classified, or never published |
| review.agent | agentic | Verify a coding agent's verdict: bound to these inputs, complete, and cited |
| runtime.duckdb | deterministic | Run setup, build, and every check on DuckDB with fixtures; publish only if clean |
| sla.budget | deterministic | The promised freshness is achievable given input SLAs and the build schedule |
| sql.fluff | deterministic | sqlfluff style and format lint of the product's authored model files (Trino) |
| sql.lint | deterministic | Parse every model, then run all registered SQL lint rules |

`kind` is one of `deterministic`, `agentic`, `external`. Gates added by plugins appear in `dpf plugins list` with the plugin that provided them.
The default pipeline is `static` (everything except `review.agent` and `command`) followed by
`review` (`review.semantic`, then `review.adversarial`). A project can replace it under `pipeline:`
in `factory.yaml`; see [PLUGINS.md](PLUGINS.md).

## Rules

| Rule | Emitted by | Summary | Fix |
| --- | --- | --- | --- |
| GATE000 | any gate | A gate crashed | Read the exception in the finding, then fix the gate or its inputs. |
| GATE001 | pipeline | A gate was held back because something it depends on did not pass | |
| LOAD001 | project load (every command) | A required product file is missing | See `dpf new product`. |
| LOAD002 | project load (every command) | A YAML file does not match its schema | Fix the named field. |
| LOAD003 | project load (every command) | A YAML file does not parse |  |
| LOAD004 | project load (every command) | product.yaml's name differs from its directory |  |
| LOAD005 | project load (every command) | Products depend on each other in a cycle |  |
| SQL001 | sql.lint | A model does not parse as Trino SQL |  |
| SQL002 | sql.lint | A model is not a single SELECT | Remove the DDL/DML and keep the query. |
| SQL003 | sql.lint | Models in a product depend on each other in a cycle |  |
| SQL004 | sql.lint | A table reference does not resolve |  |
| SQL005 | sql.lint | A model reads through a table function | Register the data in a source catalog. |
| SQL006 | sql.lint | A dependency is used in SQL but not declared in product.yaml |  |
| SQL007 | sql.lint | A dependency is declared in product.yaml but not used in SQL |  |
| SQL008 | sql.lint | A model uses a volatile function | Use dpf_as_of() for time. Codegen renders it as this environment's clock. |
| SQL009 | sql.lint | A published model uses SELECT * |  |
| SQL010 | sql.lint | A column does not resolve against the catalog or upstream contract |  |
| SQL011 | sql.lint | A model is valid but too complex for static analysis |  |
| SQL012 | sql.lint | A query depends on arbitrary row order |  |
| SQL013 | sql.lint | Unmodeled data is used without an explicit typed staging layer | Read it in a stg_ model where every column is CAST or TRY_CAST. |
| SQL014 | sql.lint | A CTE shadows a sibling model |  |
| SQL015 | sql.lint | A join has no explicit condition |  |
| CG001 | codegen.verify | Generated output differs between identical compilations |  |
| CG002 | codegen.verify | A generated statement does not parse as Trino SQL |  |
| CG003 | codegen.verify | Generated SQL touches a table outside the product's declared footprint |  |
| CG004 | codegen.verify | A contract guarantee has no generated check |  |
| CG005 | codegen.verify | A contract's physical layout refers to an unknown column |  |
| CONTRACT001 | contract.schema | A contract output has no model, or the contract declares none |  |
| CONTRACT002 | contract.schema | Model columns differ from the contract | `dpf contract sync`. |
| CONTRACT003 | contract.schema | A model column's type differs from the contract |  |
| CONTRACT004 | contract.schema | A published column's type cannot be proven statically | Wrap the expression in CAST(... AS <type>). |
| CONTRACT005 | contract.schema | A grain column is missing from the contract or nullable |  |
| CONTRACT006 | contract.schema | A non-nullable column comes unprotected from the outer side of a join | Wrap it in COALESCE, or mark it nullable. |
| CONTRACT007 | contract.schema | A custom check does not bind against the outputs |  |
| GRAIN001 | grain.proof | The contract's grain could not be proven from the SQL | Aggregate before joining, or add a primary_key to the source catalog. |
| LINEAGE001 | lineage.policy | A tagged source column reaches an output classified less sensitive than its tag | Set the classification to the tag, stop selecting the column, or waive with a reason. |
| LINEAGE002 | lineage.policy | A column with a forbidden tag reaches an output |  |
| LINEAGE003 | lineage.policy | A product weakens a pii or restricted classification from its upstream product |  |
| LINEAGE004 | lineage.policy | A tagged source column only shapes rows (WHERE, JOIN, GROUP BY, HAVING): a warning | Confirm nothing can be inferred, or classify the output; a waiver records the decision. |
| MON001 | codegen.verify | A contract SLA or source freshness promise has no generated monitor | Add `monitors` to `artifacts` in factory.yaml. |
| SLA001 | sla.budget | The freshness SLA is shorter than the build schedule |  |
| SLA002 | sla.budget | The freshness SLA cannot be met given its inputs |  |
| SLA003 | sla.budget | An input declares no freshness SLA, so the budget is unprovable |  |
| DOC001 | docs.coverage | docs/README.md is missing |  |
| DOC002 | docs.coverage | The README lacks a required section |  |
| DOC003 | docs.coverage | A column or output is undocumented |  |
| DOC004 | docs.coverage | The README mentions a column that doesn't exist |  |
| DOC005 | docs.coverage | Too few use cases are declared for this to be a data product |  |
| DOC010 | docs.examples | A SQL example in the README doesn't work |  |
| SEMVER001 | contract.semver | The version bump is too small for the contract changes |  |
| SEMVER002 | contract.semver | The version moved backward relative to the latest release |  |
| SEMVER003 | contract.immutable | A released version's content was changed in place |  |
| CONSUMER001 | contract.consumers | A consumer pins a different major version |  |
| CONSUMER002 | contract.consumers | A consumer reads a column this contract no longer offers |  |
| REVIEW001 | review.agent | No verdict exists for this review step |  |
| REVIEW002 | review.agent | The verdict is stale: the reviewed inputs have changed | Generate a new packet with `dpf review packet` and review again. |
| REVIEW003 | review.agent | The verdict skips rubric criteria or contradicts itself |  |
| REVIEW004 | review.agent | A citation refers to a file not in the packet |  |
| REVIEW005 | review.agent | A citation's quote isn't at the cited location |  |
| REVIEW008 | review.agent | Review steps required to be independent shared a session |  |
| REVIEW009 | review.agent | The reviewer requested changes |  |
| SEM001 | sql.lint | A WHERE clause cancels a LEFT JOIN | Move the predicate into the ON clause, or use INNER JOIN if that's what is meant. |
| SEM002 | sql.lint | NOT IN over a subquery that may contain NULL | Use NOT EXISTS, or filter the subquery with IS NOT NULL. |
| SEM003 | sql.lint | A join compares columns of different types | CAST both sides to the same type. |
| SEM004 | sql.lint | An aggregate is inflated by a fan-out join | Aggregate the many side in a CTE down to the join key before joining. |
| SEM005 | sql.lint | A comparison with = NULL or <> NULL is never true | Use IS NULL. |
| TRINO001 | sql.lint | Integer division truncates in Trino | Cast the numerator: CAST(a AS DOUBLE) / b. |
| TRINO002 | sql.lint | A date or timestamp is compared with a string literal | Use a typed literal: DATE '2025-01-31'. |
| TRINO003 | sql.lint | A selected column is neither grouped nor aggregated | Add it to GROUP BY, or aggregate it. |
| FLUFF.PRS | sql.fluff | sqlfluff cannot parse a model | Fix the syntax at the reported line and column. |
| FLUFF.TMP | sql.fluff | sqlfluff could not template a model | Fix the reported text. |
| FLUFF.<code> | sql.fluff | A sqlfluff style rule, e.g. FLUFF.LT01 (layout), CP01 (capitalisation) | `dpf fmt` autofixes most. |
| EXT001 | command | An external gate reported a problem |  |
| EXT002 | command | An external gate failed to run or produced unreadable output |  |
| RUNTIME001 | runtime.duckdb | The DuckDB runtime is not installed | `uv sync --extra runtime`, or remove the gate from the pipeline. |
| RUNTIME002 | runtime.duckdb | A source table has no fixture, so the runtime would prove nothing | Add `fixtures/<catalog>/<table>.csv`. See docs/RUNTIME.md. |
| RUNTIME003 | runtime.duckdb | A setup, build, or publish statement cannot be transpiled faithfully or failed to run | Fix the SQL, or rewrite it in a form DuckDB can express. |
| RUNTIME004 | runtime.duckdb | A generated check returned violating rows on the fixtures (warning-severity checks warn only) | Fix the model or contract, or an unrealistic fixture. |
| RUNTIME005 | runtime.duckdb | A fixture is invalid or could not be loaded | Match the catalog's columns, types, and NOT NULLs. |
| RUNTIME006 | runtime.duckdb | A check could not be transpiled or run, so it counts as failed | Fix the check SQL. |
| RUNTIME007 | runtime.duckdb | A product was not run because an upstream product did not publish | Fix the upstream product first. |
| WAIVER001 | pipeline (waiver audit) | A waiver has expired |  |
| WAIVER002 | pipeline (waiver audit) | A waiver no longer matches any finding |  |

## Sensitivity propagation (lineage.policy)

Source columns are tagged in the catalog (`tags: [pii]`, `tags: [restricted]`). The gate traces every
published column back to source columns, through sibling models and consumed products, and
requires the contract `classification` to be at least as sensitive as the tag (`pii` for a `pii`
tag, `restricted` for a `restricted` tag; the order is public, internal, confidential, pii,
restricted). Tags listed in the gate's `forbidden_tags` may not reach any output at all.

- **Direct** influence is a tagged column anywhere in the output's projection expression. A CASE
  condition counts as direct on purpose: a bucket or boolean of a tagged value still discloses
  something about it (`age_band` from `date_of_birth`). Violations are errors (`LINEAGE001`).
  A downgrade is accepted only by a waiver with an owner and reason; waivers do not carry across
  products, so a consumer that republishes a waived column needs its own.
- **Indirect** influence is a tagged column that only decides which rows exist or how they group
  (WHERE, JOIN ON, GROUP BY, HAVING, QUALIFY, ORDER BY). It is a warning (`LINEAGE004`), applied to
  every column of the affected model, because the value never leaves the source.

`dpf lineage PRODUCT --pii` prints the same analysis, and `pii_lineage.json` in each bundle lists
every sensitive output column with its source columns, tag, path, influence, and waiver.

Known blind spots, which no test claims to cover: conditional leakage through an indirect path
that is effectively an oracle (for example one output row per person selected with a WHERE on a
tagged column), custom check SQL in contracts (not traced), values reaching an output through a
user-defined function the factory cannot see into (arguments are counted, the function body is
not), `SELECT *` is rejected earlier by `SQL009`, and a downstream product's classification is only
as good as the upstream tags: untagged source columns are never flagged. Columns of unmodeled
sources (`modeled: false`) are traced like any other source.

## SLA monitors (monitors artifact)

The `monitors` artifact (on by default) writes `monitors.sql` and `monitors.json` into every bundle:
one freshness monitor per output (from `"<table>$snapshots"` `committed_at`) and one per consumed
source with a `freshness_sla` (stream sources by their declared event time, batch sources by
snapshot commit time). Each query returns one row with `breached`. `MON001` fires when the
contract or a consumed source promises freshness that no generated monitor covers.

## sql.fluff (style lint)

`sql.fluff` runs sqlfluff in-process on `products/<p>/models/*.sql`, the authored files only, never
generated bundles. Dialect is fixed to `trino` and the templater to `raw`. Findings have the rule
id `FLUFF.<sqlfluff code>`, with file, line and column. Waive, or change severity, by that full id
(`FLUFF.LT05`). A file sqlfluff cannot parse yields `FLUFF.PRS` rather than passing silently.
`dpf_as_of()` and the `source.`/`product.` names parse as an ordinary function and dotted
tables, so no preprocessing is needed. `-- noqa: LT05` comments work as in sqlfluff.

Configuration layers, later wins: dpf defaults, the project's `.sqlfluff` (read from the project
root only, user-level sqlfluff config is ignored so results are reproducible), then gate `with:`
options (`rules`, `exclude_rules`, `max_line_length`, `config` for an extra file).

Defaults: two-space indent, 100 columns (as ruff), lower-case function names (`dpf_as_of()`,
`date_diff`, `cast`). Every other sqlfluff rule is on, except the ones dpf already owns or that
would be unsafe:

| Excluded | Why |
| --- | --- |
| `references` (RF01-RF06) | sqlfluff has no schema. `SQL004`/`SQL010` resolve names against the catalog and contracts, and logical names are not real tables. |
| AM04 | Unknown result columns from `SELECT *`: `SQL009` and the contract gates own it. |
| AM08 | Implicit cross join: `SQL015` owns join conditions. |
| CV05 | `= NULL`: `SEM005`. |
| ST06 | Its autofix reorders SELECT targets, which changes output column order. |
| ST09 | Its autofix swaps the operands of join conditions, which is churn. |

`dpf fmt [PRODUCTS]` applies sqlfluff's autofixes to model files. Review the diff: formatting changes
the product hash, and with it any released version's content.
