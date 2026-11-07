# Plugins

The built-in gates use the same API as plugins. A plugin can add gates, SQL lint rules, rule
documentation, catalog adapters, reporters, artifact generators, review rubrics, and hooks.
`examples/banking/plugins/bank_policy.py` and `examples/banking/tools/check_owner.py` are the
working examples used below.

The public API lives in `dpf.plugins.api` (`Gate`, `GateContext`, `LintContext`, `ArtifactContext`,
`RuleDoc`, `InputScope`, `PipelineEvent`), plus `dpf.findings` (`Finding`, `Severity`, `GateOutcome`,
`Status`, `GateKind`) and `dpf.review` (`Rubric`, `Criterion`).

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
    deterministic: true
    inputs: [tools/check_owner.py]
```

`with` options:

| Option | Default | Meaning |
| --- | --- | --- |
| `run` | required | argv list, or a string split with `shlex`. No shell is used. The command runs from the project root. |
| `format` | `dpf` | `dpf`, `sarif`, or `exit-code`. |
| `deterministic` | `false` | `true` allows caching of the result and treats it as reproducible. |
| `inputs` | `[]` | Project files the answer depends on, including the tool itself. Their hashes are part of the cache key. |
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
methods that check for conflicts. `add_rule_doc` always replaces, and `add_hook` always appends.

## Registry methods

`register(registry, options)` receives the `Registry`.

| Method | Registers | Notes |
| --- | --- | --- |
| `add_gate(GateClass)` | A pipeline gate | The class needs a class-level `id`. Use it in the pipeline with `uses: <id>`. |
| `add_lint_rule(rule_id, fn, doc=None)` | A SQL lint rule | `fn(LintContext) -> Iterable[Finding]`, run per model inside `sql.lint`. `rule_id` is the registry key (e.g. `bank.no_sensitive_names`); the finding's `rule` is separate. An optional `RuleDoc` is registered too. |
| `add_rule_doc(RuleDoc)` | Docs for `dpf explain` | `RuleDoc(id, summary, explanation="", fix="")`. |
| `add_catalog_adapter(name, adapter)` | A source catalog adapter | `adapter(name, options, root) -> SourceCatalog`. Used by `catalogs: {x: {adapter: name, ...}}`; the extra keys are passed as `options`. Built-in: `yaml`. |
| `add_reporter(name, fn)` | An output format | `fn(PipelineRun) -> str`, selected with `--format name`. Built-in: `text`, `json`, `sarif`, `junit`, `github`. |
| `add_artifact(name, generator)` | A bundle file generator | `generator(ArtifactContext) -> {relative path: content}`. Enable with `artifacts: [catalog, docs, name]` in `factory.yaml`. Must be deterministic (`codegen.verify` checks). Cannot overwrite `01_`-`04_` files or `manifest.json`. |
| `add_rubric(Rubric)` | A review rubric | Used by `review.agent` with `with: {rubric: <id>}`. |
| `add_hook(fn)` | An event hook | `fn(PipelineEvent, payload)`. `gate_finished` gets a `GateResult`; `pipeline_finished` gets the `PipelineRun`. |

The banking plugin's `register` shows most of them:

```python
DPF_API_VERSION = 1


def register(registry, options):
    SUFFIXES[:] = options.get("money_suffixes", ["_balance", "_amount"])
    registry.add_gate(MoneyIsDecimalGate)
    registry.add_lint_rule(
        "bank.no_sensitive_names",
        no_sensitive_names,
        RuleDoc(
            "BANK001",
            "A model outputs a column with a forbidden name",
            "Lineage catches these by origin...",
            "Remove the column.",
        ),
    )
    registry.add_rule_doc(RuleDoc("BANK002", "A money column isn't DECIMAL"))
    registry.add_artifact("masked_views", masked_views)
    registry.add_rubric(FAIR_LENDING)
```

## Writing a gate

```python
class MoneyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MoneyIsDecimalGate(Gate):
    id = "bank.money_is_decimal"
    summary = "Money columns must be DECIMAL, since floats can't represent cents exactly"
    Config = MoneyConfig

    def run(self, ctx: GateContext) -> Iterator[Finding]:
        ...
        yield ctx.finding("BANK002", "msg", file=f"{ctx.product.rel_dir}/contract.yaml", hint="...")
```

`run` returns either an iterable of `Finding` or a `GateOutcome(findings, metrics, status,
next_action)`. A gate runs once per product. If `run` raises, the gate is recorded as `errored`
with a `GATE000` finding, and the factory continues.

Gate class attributes:

| Attribute | Default | Meaning |
| --- | --- | --- |
| `id` | required | The name used in `uses:`. |
| `summary` | `""` | Shown by `dpf plugins list`. |
| `kind` | `GateKind.DETERMINISTIC` | `DETERMINISTIC` (pure function of the fingerprinted inputs), `AGENTIC` (outside judgement, evidence checked), or `EXTERNAL` (may not be reproducible). |
| `scope` | `InputScope.CLOSURE` | What can change the answer: `CLOSURE` is the product, its upstream products, and their source schemas; `PROJECT` is every product (for gates that look at consumers). |
| `Config` | `EmptyConfig` | A pydantic model validating the gate's `with:` block. Use `extra="forbid"`. Validated for the whole pipeline before anything runs. |
| `version` | `"1"` | Bump when the gate's logic changes, so cached results and recorded evidence go stale. |
| `extra_inputs(ctx)` | `None` | Method. Return anything else the answer depends on (a hashable/JSON-able value). `review.agent` returns the verdict file hash; `command` returns the hashes of `inputs`. |
| `cacheable(ctx)` | true if `kind` is deterministic | Method. Return false to never cache. |

`GateContext` has `project`, `product`, `analysis` (this product's SQL analysis, including
`lineage`), `project_analysis`, `config` (the validated `Config`), `gate_id`, `env`, `compiled()`,
and `finding(rule, message, severity=ERROR, file=None, line=None, hint=None)`.

A lint rule is a function instead of a gate: `fn(ctx: LintContext)` with `project`, `product`,
`analysis`, `model` (a `ModelAnalysis`, with `.ast`, a sqlglot expression, and `.model.path`). It
yields `Finding`s and runs inside `sql.lint`.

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

## API version

Every plugin module must set `DPF_API_VERSION = 1`, matching `dpf.plugins.api.API_VERSION`. Any
other value, or a missing one, raises `PluginError` at load: "targets plugin API ... this factory
provides 1". A plugin must also define `register(registry, options)`. Errors in `register` are
wrapped in `PluginError`. `PluginError` and other `FactoryError`s print `error: ...` and exit 2.

## Plugins and cache keys

Each gate result is cached in `.dpf/cache/<fingerprint>.json` and recorded as a fingerprint in
evidence. The fingerprint hashes: gate ID and `version`, the validated `with` config, the input
identity for its `scope` (closure hash or project hash), `extra_inputs`, the environment name, the
toolchain (dpf and sqlglot versions), and the plugin identity of the whole registry.

Plugin identity is mixed into every gate's fingerprint, not only that plugin's gates:

- `path` plugin: hash of the file, plus its `options`.
- `module` plugin: hash of the module's own source file (not the rest of its package), plus `options`.
  A module with no source file is identified by name only.
- entry point: the installed distribution version. Options are not used.
- built-ins: the dpf version.

Consequences: editing a plugin file, changing its `options`, adding or removing a plugin, or
upgrading dpf or sqlglot invalidates every cached result and makes recorded evidence fail
`dpf prove`. Changing only `severity` or waivers does not, since policy is applied after the cache.
Helper files a plugin imports are not hashed: list the ones that matter in a gate's `extra_inputs`,
or bump `version`. Only deterministic gates are cached. An `external` gate (the `command` gate)
caches only when `deterministic: true`, and its answer is keyed on the hashes of the files in
`inputs`; anything the tool reads that is not listed there can go stale undetected.
