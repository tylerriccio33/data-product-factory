# Plugins

A plugin adds gates, SQL lint rules, rule documentation, catalog adapters, reporters, artifact
generators, review rubrics, and hooks. `examples/banking/plugins/bank_policy.py` and
`examples/banking/tools/check_owner.py` are the working examples used below.

## The contract

**One import.** A plugin imports everything it needs from `dpf.plugins` and nothing else from
`dpf`. The loader parses the plugin's source and raises `PluginError`, naming the file and line,
for any other `dpf.*` import (`import dpf.x`, `from dpf.x import y`, `from dpf import x`, and
string literals passed to `import_module` / `__import__`). Python can't be fully sandboxed, so this
does not catch a module name built at runtime, attribute access through `sys.modules`, or a helper
module the plugin imports (only the plugin's own source file, or for a package every `.py` file in
it, is scanned). It guards against accidents; the rest is on the author.

**Peers of the core checks: read everything, change nothing.** A plugin gate, lint rule or artifact
generator can see all that a built-in check sees: every product, the dependency graph, every query
as written, the compiled plan, the sources, the contracts. It sees them through frozen views
defined in `dpf.plugins`, never through the factory's own `Project`, `Product` or analyses, so those
can change without breaking plugins. The one difference from a built-in is the type of the
context, not the information in it. See [What plugins can see](#what-plugins-can-see).

**Registration only.** `register(registry, options)` receives a `PluginRegistry`: the `add_*`
methods and nothing else (no lookups, no view of other plugins). Each is checked at registration and
raises `PluginError` naming the plugin: a gate must subclass `Gate`, define a string `id`, implement
`run`, and have a pydantic `Config`; everything else must be callable (a `Rubric` must be a
`Rubric`). A duplicate id, including a rule documentation id, is an error unless the plugin sets
`override: true`. Third-party ids get no special namespace: they collide with built-ins the same
way, so prefix yours (`bank.`, `BANK001`).

| Extension point | You implement | You register with | It must guarantee |
| --- | --- | --- | --- |
| Gate | Subclass `Gate`: `id`, `run(ctx: GateContext) -> GateOutcome \| Iterable[Finding]`, optional `Config`, `kind`, `scope`, `extra_inputs` | `add_gate(GateClass)` | Same inputs, same findings (for `kind = DETERMINISTIC`). Reads only `ctx` and files under the project root. No side effects. A raise becomes `ERRORED` (`GATE000`), not a crash. |
| Lint rule | `fn(LintContext) -> Iterable[Finding]` | `add_lint_rule(rule_id, fn, doc=None)` | Pure and deterministic, one call per model. |
| Rule docs | `RuleDoc(id, summary, explanation, fix)` | `add_rule_doc(doc)` | One doc per rule id; a repeat needs `override`. |
| Catalog adapter | `fn(name, options, root) -> SourceCatalog` | `add_catalog_adapter(name, fn)` | Deterministic for the same files; read-only. |
| Reporter | `fn(RunSummary) -> str` | `add_reporter(name, fn)` | Pure: returns text, writes nothing. |
| Artifact generator | `fn(ArtifactContext) -> {relative path: content}` | `add_artifact(name, fn)` | Deterministic (`codegen.verify` checks); no I/O; cannot overwrite `01_`-`04_` files or `manifest.json`. |
| Rubric | `Rubric(id, title, instructions, criteria=[Criterion(...)])` | `add_rubric(rubric)` | Static data. |
| Hook | `fn(GateResult)` or `fn(RunSummary)`, per event | `add_hook(PipelineEvent.X, fn)` | Observes only. It gets a private copy; if it raises, the run continues and the error is reported as a `HOOK001` warning. |
| External tool | An executable speaking JSON, SARIF, or an exit code | `uses: command` in the pipeline | See [External tool](#4-external-tool-command-gate). |

**API version.** Every plugin sets `DPF_API_VERSION = 1`, and the factory requires an exact match.
A plugin written for another version fails at load with a clear error rather than half working.
The version changes only when something in `dpf.plugins.__all__` changes incompatibly. Anything not
exported by `dpf.plugins` is not part of the API.

**Dependency direction.** Plugins depend on `dpf.plugins`; the factory (pipeline, built-in gates,
project loading) depends on `dpf.plugins`. `dpf.plugins.bridge` (the factory side of the views) is the only module that reads the core's objects, and plugins never import it. `dpf.plugins` otherwise depends on the factory only for a few names
imported lazily (`Rubric`, `Criterion`, `CatalogAdapter`, the source catalog models) and for
`load_registry`, which imports the built-ins at call time.
`tests/test_plugin_boundary.py` checks this on the source.

## What plugins can see

Gates, lint rules and artifact generators all get the same three things, through one shape:
`ctx.project` (everything), `ctx.product` (the product being checked), and `ctx.env`. A lint rule also
has `ctx.model`; a gate has `ctx.config`, `ctx.gate_id`, `ctx.finding(...)` and `ctx.bundle()`; an
artifact generator has `ctx.options`. Every context has `ctx.plan()` (this product's plan in
`ctx.env`), `ctx.read_text(relpath)` and `ctx.list_files(glob)`.

**The guarantee.** Everything is read-only with no side effects. Views are frozen dataclasses holding
tuples and read-only mappings. Anything mutable that you ask for is a private copy (`model.ast`,
`product.pii_report()`), so editing it has no effect on the factory or on other plugins. A plugin
has no way to write to the project, and must not (a gate that writes files breaks determinism).
Everything below is covered by `API_VERSION`; the sqlglot tree in `model.ast` is sqlglot's API.

| Type | What it gives you |
| --- | --- |
| `ProjectInfo` (`ctx.project`) | `root`, `products` (all of them, built on first access), `product(name)`, `topo_order`, `upstream(name)`, `consumers(name)`, `closure(name)`, `environments` (`EnvironmentInfo`), `catalogs` (`CatalogInfo`, all source tables), `source("catalog.table")`, `default_env`, `read_text(relpath)`, `list_files(glob)` |
| `ProductInfo` | `name`, `version`, `owner`, `domain`, `description`, `tags`, `use_cases`, `rel_dir`, `readme`, `waivers`, `outputs`, `sla`, `models`, `consumed_sources`, `consumed_products`, `lineage` (terminal), `grain_proofs`, `pii_report()`, `plan(env=None)` |
| `OutputInfo` / `ColumnInfo` / `CustomCheckInfo` | The full contract: `grain`, `min_rows`, table layout (`partitioning`, `sorted_by`, `format`), custom checks; per column `type`, `nullable`, `classification`, `description`, `accepted_values`, `min`, `max`, `references` |
| `ModelInfo` | `name`, `path`, `sql` (exactly as written, comments included), `lines`, `ast` (a copy), `refs`, `columns`, `types` (inferred), `lineage` (direct), `row_influence`, `keys` (provable unique column sets), `comments`, `grep(regex)`, `rendered_sql(env=None)` |
| `PlanInfo` (`ctx.plan()`) | `env`, `models` (in build order, each with `rendered_sql`), `setup_statements`, `build_statements`, `publish_statements`, `checks`, `core_files` (`01_`-`04_`), and name resolution: `published_name`, `staging_name`, `intermediate_name`, `source_name` |
| `SourceInfo` | `name`, `physical`, `kind`, `modeled`, `description`, `primary_key`, `freshness_sla`, `stream` (`event_time`, `allowed_lateness`), `columns` (with `tags`) |
| `GrainProof` | `output`, `grain`, `proven` (False means no proof was found, not that the grain is wrong), `provable_keys` |
| `RunSummary` | What hooks and reporters get: `profile`, `exit_code`, `results`, `load_findings`, `next_actions`, `warnings`, `for_product(name)` |

**Comments and grep.** `model.comments` returns every comment with `line`, `column`, `text` and
`kind`. `model.grep(regex)` returns `GrepMatch(line, column, text, line_text, region)` where `region`
is `code`, `string` or `comment`. Both come from a small SQL lexer that understands `'strings'`,
`"identifiers"` (a doubled quote escapes) and both comment styles, so a `--` inside a string is not a
comment. A quoted identifier counts as code. A regex that spans regions is classified by where it
starts.

**Line numbers.** Nodes of `model.ast` carry their source line; `node_line(node)` reads it, and
`ctx.finding(rule, message, node=node)` on a `LintContext` uses it. Pass `line=` to override.

**Files.** `read_text` and `list_files` work on anything under the project root and raise
`PluginError` for a path that escapes it (`..`, absolute paths, symlinks out). `.git`, `.dpf`,
`.venv` and `__pycache__` are skipped by `list_files`. A gate that reads a file the factory does not
model should return its hash from `extra_inputs`, so `dpf prove` notices when it changes.

**Plan and bundle.** `plan.core_files` is the four generated SQL files. `GateContext.bundle()` is the
complete bundle, artifacts included. An artifact generator cannot see the bundle it contributes to
(that would recurse), only `plan.core_files`.

**Cost.** Views are built lazily and shared across a run: the plan, rendered SQL, grain proofs and
PII report are computed the first time something asks for them.

**Not exposed.** Expression-level type inference (the built-in `integer_division` rule uses it;
`model.types` covers output columns only), the `qualified` AST, review packets and verdicts, release
manifests, and the evidence files.

## The five forms

Plugins are loaded in this order: built-ins, installed entry points, then the `plugins:` list in
`factory.yaml`, in list order. A plugin that loads later cannot silently replace an earlier
registration (see `override`).

### 1. Local file (`path`)

```yaml
plugins:
  - path: plugins/bank_policy.py          # relative to the project root
    options: {money_suffixes: [_balance, _amount, _limit]}
```

The file is imported directly. It must define `DPF_API_VERSION = 1` and
`register(registry, options)`. `options` is the dict from `factory.yaml`. Scaffold one with
`dpf plugins new <name>`, which writes `plugins/<name>.py` with an example gate and lint rule
(you still add it to `factory.yaml` yourself).

### 2. Importable module (`module`)

```yaml
plugins:
  - module: acme_dpf_rules
    options: {}
```

Imported with `importlib.import_module`, so it must be on the Python path. Same contract as a file.

### 3. Entry point (`dpf.plugins`)

A pip-installed package declares:

```toml
[project.entry-points."dpf.plugins"]
acme = "acme_dpf_rules"
```

The entry point must load to a module with `DPF_API_VERSION` and `register`. Entry points receive an
empty `options` dict. Set `entry_points: false` in `factory.yaml` to ignore installed entry points.
They are registered under the name `entry-point:<name>`.

### 4. External tool (`command` gate)

Not a Python plugin: the built-in `command` gate runs any executable as a gate. Use it from the
pipeline, with `uses: command`. From the banking example:

```yaml
- uses: command
  id: bank.owner_directory          # give each command gate its own id
  with:
    run: [python3, tools/check_owner.py]
    format: dpf
    inputs: [tools/check_owner.py]
```

`with` options:

| Option | Default | Meaning |
| --- | --- | --- |
| `run` | required | argv list, or a string split with `shlex`. No shell is used. The command runs from the project root. |
| `format` | `dpf` | `dpf`, `sarif`, or `exit-code`. |
| `inputs` | `[]` | Project files the answer depends on, including the tool itself. Their hashes are recorded in evidence, so `dpf prove` notices when they change. |
| `timeout_seconds` | `120` | A timeout produces an `EXT002` finding. |
| `rule` | `EXT001` | Rule ID for `exit-code` failures, and the default for findings that omit `rule`. |

`run` placeholders: `{product}`, `{product_dir}`, `{bundle_dir}`, `{version}`. Before the tool runs,
the product's bundle is compiled and written to `target/<env>/<product>/`, so `{bundle_dir}` is
populated.

Input on stdin is JSON:

```json
{"api_version": 1, "product": "...", "version": "...", "product_dir": "products/x",
 "contract": {...}, "models": {"name": {"path": "...", "sql": "..."}}, "lineage": {...}}
```

Output formats:

- `dpf`: stdout is JSON `{"findings": [...], "metrics": {...}}`. Each finding has `message`
  (required), and optionally `rule` (default `rule` option), `severity` (`error`, `warning`,
  `info`; default `error`), `file`, `line`, `column`, `hint`. `metrics` is optional.
  Invalid JSON or an invalid finding gives `EXT002`.
- `sarif`: stdout is a SARIF 2.1 document. Each result becomes a finding: `ruleId` (default: the
  `rule` option), `level` (`error`, `warning`, `note` map to error, warning, info; anything else
  is a warning), `message.text`, and the first location's file and start line.
- `exit-code`: exit 0 passes. Any other exit is one error finding (`rule` option) containing the
  last 2000 characters of stdout and stderr.

A tool that cannot start or times out gives `EXT002`. The exit code of a `dpf` or `sarif` tool is
not used; only the JSON counts.

### 5. `override: true`

```yaml
plugins:
  - path: plugins/my_lint.py
    override: true
```

Registering an ID that already exists (a gate, lint rule, catalog adapter, reporter, artifact
generator, or rubric) raises `PluginError`, naming both plugins. `override: true` on a plugin lets
that plugin replace existing registrations. It applies to that plugin only, and only to the `add_*`
methods that check for conflicts, including `add_rule_doc` (`add_hook` always appends).

## Registering and writing

`register(registry, options)` receives a `PluginRegistry` and the `options` dict from `factory.yaml`.
Validate options with a pydantic model so typos fail at load, and pass them to the
gate by building the class from them rather than through module globals. The banking plugin does
this:

```python
from dpf.plugins import Gate, GateContext, PipelineEvent, PluginRegistry, RuleDoc

DPF_API_VERSION = 1


class BankOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    money_suffixes: list[str] = ["_balance", "_amount"]


def money_is_decimal_gate(suffixes: list[str]) -> type[Gate]:
    money = tuple(suffixes)

    class MoneyIsDecimalGate(Gate):
        id = "bank.money_is_decimal"
        summary = "Money columns must be DECIMAL, since floats can't represent cents exactly"

        def run(self, ctx: GateContext) -> Iterator[Finding]:
            for name, output in sorted(ctx.product.outputs.items()):
                for column in output.columns:
                    if column.name.endswith(money) and not column.type.upper().startswith(
                        "DECIMAL"
                    ):
                        yield ctx.finding("BANK002", f"{name}.{column.name} is {column.type}")

    return MoneyIsDecimalGate


def register(registry: PluginRegistry, options: dict) -> None:
    config = BankOptions.model_validate(options)
    registry.add_gate(money_is_decimal_gate(config.money_suffixes))
    registry.add_lint_rule("bank.no_sensitive_names", no_sensitive_names, RuleDoc("BANK001", "..."))
    registry.add_rule_doc(RuleDoc("BANK002", "A money column isn't DECIMAL"))
    registry.add_artifact("masked_views", masked_views)
    registry.add_rubric(FAIR_LENDING)
```

| Method | Registers | Notes |
| --- | --- | --- |
| `add_gate(GateClass)` | A pipeline gate | Use it in the pipeline with `uses: <id>`. |
| `add_lint_rule(rule_id, fn, doc=None)` | A SQL lint rule | `fn(LintContext) -> Iterable[Finding]`, run per model inside `sql.lint`. `rule_id` is the registry key (e.g. `bank.no_sensitive_names`); the finding's `rule` is separate. An optional `RuleDoc` is registered too. |
| `add_rule_doc(RuleDoc)` | Docs for `dpf explain` | `RuleDoc(id, summary, explanation="", fix="")`. |
| `add_catalog_adapter(name, adapter)` | A source catalog adapter | `adapter(name, options, root) -> SourceCatalog`. Used by `catalogs: {x: {adapter: name, ...}}`; the extra keys are passed as `options`. Built-in: `yaml`. |
| `add_reporter(name, fn)` | An output format | `fn(RunSummary) -> str`, selected with `--format name`. Built-in: `text`, `json`, `sarif`, `junit`, `github`. |
| `add_artifact(name, generator)` | A bundle file generator | `generator(ArtifactContext) -> {relative path: content}`. Enable with `artifacts: [catalog, docs, name]` in `factory.yaml`. |
| `add_rubric(Rubric)` | A review rubric | Used by `review.agent` with `with: {rubric: <id>}`. |
| `add_hook(event, fn)` | An event hook | `PipelineEvent.GATE_FINISHED`: `fn(GateResult)`. `PipelineEvent.PIPELINE_FINISHED`: `fn(RunSummary)`. |

## Writing a gate

`run` returns either an iterable of `Finding` or a `GateOutcome(findings, metrics, status,
next_action)`. A gate runs once per product. If `run` raises, the gate is recorded as `errored`
with a `GATE000` finding, and the factory continues.

Gate class attributes:

| Attribute | Default | Meaning |
| --- | --- | --- |
| `id` | required | The name used in `uses:`. |
| `summary` | `""` | Shown by `dpf plugins list`. |
| `kind` | `GateKind.DETERMINISTIC` | `DETERMINISTIC` (pure function of its inputs), `AGENTIC` (outside judgement, evidence checked), or `EXTERNAL` (may not be reproducible). |
| `scope` | `InputScope.CLOSURE` | What evidence covers: `CLOSURE` is the product, its upstream products, and their source schemas; `PROJECT` is every product (for gates that look at consumers). |
| `Config` | `EmptyConfig` | A pydantic model validating the gate's `with:` block. Use `extra="forbid"`. Validated for the whole pipeline before anything runs. |
| `extra_inputs(ctx)` | `None` | Method. Return anything else the answer depends on (a JSON-able value), such as the hash of a file under the project root. It goes into evidence. |

A lint rule is a function instead of a gate: `fn(ctx: LintContext)` yields `Finding`s and runs
inside `sql.lint`. `ctx.model.ast` is the parsed statement.

## Pipeline configuration

By default the pipeline is the built-in `static` and `review` stages (see [RULES.md](RULES.md)).
Define `pipeline:` in `factory.yaml` to replace it entirely, as the banking example does.

```yaml
pipeline:
  profiles:
    fast: [static, policy]          # used by `dpf check`
    full: [static, policy, review]  # used by `dpf verify`, `review status`, `release`
  stages:
    - name: static
      continue_on_failure: false    # default; a failed stage holds back later stages
      gates:
        - uses: sql.lint
        - uses: contract.schema
          needs: [sql.lint]
        - uses: lineage.policy
          needs: [sql.lint]
          with: {forbidden_tags: [restricted]}
    - name: review
      gates:
        - uses: review.agent
          id: review.fair_lending
          needs: [review.adversarial]
          tags: [model-input]
          severity: {REVIEW009: warning}
          allow_failure: false
          with: {rubric: fair_lending}
```

Gate entries:

| Key | Meaning |
| --- | --- |
| `uses` | Registered gate ID. |
| `id` | Unique ID for this entry. Defaults to `uses`. Required when the same gate appears twice (duplicate IDs are a config error). |
| `with` | Config for the gate's `Config` model. Unknown keys are errors. |
| `needs` | IDs of earlier entries. If one failed, errored, is pending, or is blocked, this one is `blocked` and not run. Must refer to an earlier gate. |
| `severity` | `{RULE: error\|warning\|info}` overrides, applied after caching. |
| `products` | Only run for these product names. |
| `tags` | Only run for products with at least one of these tags in `product.yaml`. |
| `allow_failure` | A failed result becomes passed, with its errors downgraded to warnings. |

Stages run in order for each product. If a gate in a stage fails or errors and the stage has
`continue_on_failure: false` (the default), gates in later stages are `blocked`. `continue_on_failure:
true` lets later stages run. Profiles map a name to a list of stages. `fast` is used by `dpf check`
and `full` by `dpf verify`; if `full` is not defined it means all stages. Using a profile that names
an unknown stage is a config error, exit 2.

Gate config, unknown gate IDs, and bad `needs` are validated before anything runs. `dpf plugins list`
prints the resulting pipeline.

## Plugins and evidence

`dpf verify` records, per gate, a fingerprint of everything its answer depends on: the gate id, the
validated `with` config, the identity of its inputs for its `scope`, `extra_inputs`, the
environment, the toolchain (dpf and sqlglot versions), and the identity of the plugins in the
registry. `dpf prove` recomputes them and reports any gate whose inputs changed. There is no result
cache: every run executes every gate.

Plugin identity is mixed into every gate's fingerprint:

- `path` plugin: hash of the file, plus its `options`. Helper files it imports are not hashed.
- `module` plugin: hash of the module's own source file, plus `options`. Same limit.
- entry point: the installed distribution's version only. A local edit to an installed package
  that keeps its version is not noticed. Options are not used.
- built-ins: the dpf version.

So editing a plugin file, changing its `options`, adding or removing a plugin, or upgrading dpf or
sqlglot makes recorded evidence fail `dpf prove`. Changing only `severity` or waivers does not,
since policy is applied after the gate runs. If a gate depends on files outside the product or the
plugin, return their hashes from `extra_inputs`. The `command` gate does this for its `inputs`.
