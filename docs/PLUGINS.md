# Plugins

Every check is a plugin. sqlfluff is a plugin, model review is a plugin, the DuckDB test run is a
plugin, and so is every rule in [RULES.md](RULES.md). The ones that ship with dpf are always on;
the plugins you list in `factory.yaml` are added on top. There is no separate pipeline to
configure: a gate that a plugin registers runs.

`examples/banking/plugins/bank_policy.py` and `examples/banking/tools/check_owner.py` are the working
examples used below.

## The model

A plugin is a Python module with two things:

```python
from dpf.plugins import Gate, GateContext, Finding, Registry, RuleDoc

DPF_API_VERSION = 2


def register(registry: Registry, options: dict) -> None:
    registry.add_gate(...)
    registry.add_lint_rule(...)
```

`register` receives the factory's one `Registry` and the plugin's `options` from `factory.yaml`.
The built-in plugins in `src/dpf/plugins/builtin/` are written exactly this way and loaded through
the same function.

**Load order.** Built-in plugins (in the order of `BUILTINS`), then installed entry points, then the
`plugins:` list in `factory.yaml`, in list order. Gates run in that order too, once per product.

**Built-in plugins.** All always on:

| Plugin | Registers | Options |
| --- | --- | --- |
| `core` | the `yaml` catalog adapter, the `catalog`, `docs`, `monitors` and `pii_lineage` artifacts, framework rules (`GATE*`, `LOAD*`, `HOOK001`) | none |
| `sql_lint` | `sql.lint` and every built-in SQL lint rule | none |
| `contract` | `contract.schema`, `contract.consumers` | none |
| `codegen` | `codegen.verify` | none |
| `lineage` | `lineage.policy` | `forbidden_tags` (default `[restricted]`) |
| `grain` | `grain.proof` | none |
| `sla` | `sla.budget` | none |
| `docs` | `docs.coverage`, `docs.examples` | `required_sections`, `min_description_length` (15), `min_use_cases` (2) |
| `fluff` | `sql.fluff` | `rules`, `exclude_rules`, `max_line_length`, `config` (see [RULES.md](RULES.md)) |
| `runtime` | `runtime.duckdb` | none |
| `command` | one gate per command | `{<gate id>: {run, timeout_seconds, rule}}` (default none) |
| `review` | the `semantic` and `adversarial` rubrics; one `review.<rubric>` gate per rubric | `rubrics` (default none) |

Built-ins cannot be turned off. Give one options with a `builtin:` entry, which configures it in
place (it is not loaded twice, and naming a built-in twice is an error):

```yaml
plugins:
  - path: plugins/bank_policy.py
    options: {money_suffixes: [_balance, _amount, _limit]}
  - builtin: lineage
    options: {forbidden_tags: [restricted]}
  - builtin: command
    options:
      bank.owner_directory: {run: [python3, tools/check_owner.py, "{product_dir}"]}
  - builtin: review
    options: {rubrics: [semantic, adversarial, fair_lending]}

severity: {SQL015: error}   # rule id -> error | warning | info, for any plugin's findings
```

Invalid options are a `PluginError` at load (exit 2), naming the plugin.

**Adding a built-in.** Write `src/dpf/plugins/builtin/<name>.py` with `register(registry, options)`
and add `<name>` to `BUILTINS` in `src/dpf/plugins/builtin/__init__.py`. That is all: it is now on
for every project. If the module imports only `dpf.plugins`, add it to `PUBLIC_ONLY` too
(`tests/test_plugin_parity.py` checks that list).

## The API

`dpf.plugins` is the one module a plugin may import from dpf. It exports the plugin classes and
re-exports the factory's real types, so a plugin reads exactly what a built-in check reads: there
are no copies or views.

| Name | What it is |
| --- | --- |
| `Gate` | Base class: `id`, `run(ctx: GateContext)`, optional `summary`, `kind`, `needs` |
| `GateContext` | `project`, `product`, `project_analysis`, `analysis` (this product's), `env`, `gate_id`, `compiled()`, `bundle()`, `finding(...)` |
| `LintContext` | The same, plus `model` (a `ModelAnalysis`); `finding(rule, message, severity, node=, hint=, line=)` locates the finding in the model file |
| `ArtifactContext` | The same, plus `compiled` (the `CompiledProduct` the artifact joins) |
| `Registry` | `add_gate`, `add_lint_rule`, `add_rule_doc`, `add_catalog_adapter`, `add_artifact`, `add_rubric`, `add_hook`; `rubric(id)` and `catalog_adapter(name)` look things up |
| `Project`, `Product`, `ModelFile` | The loaded project: `products`, `catalogs`, `config`, `registry`, `topo_order`, `upstream()`, `consumers()`, `closure()`, `source_table()`; per product `spec`, `contract`, `models`, `readme`, `rel_dir` |
| `ProjectAnalysis`, `ProductAnalysis`, `ModelAnalysis`, `Ref`, `ColumnRef` | The static analysis: per model `ast`, `qualified`, `refs`, `columns`, `types`, `lineage`, `row_influence`, `keys`, and `name`, `path`, `sql` |
| `CompiledProduct`, `CompiledModel`, `CompiledCheck`, `Naming` | The compiled plan: models in build order with their SQL, the statements, the checks, and physical names (`naming.published(product, table)`) |
| `Contract`, `ContractOutput`, `ContractColumn`, `ProductSpec`, `SourceCatalog`, `SourceTable`, `SourceColumn`, `StreamConfig` | The YAML models |
| `Finding`, `Severity`, `Status`, `GateKind`, `GateOutcome`, `GateResult`, `PipelineRun` | Results |
| `RuleDoc`, `Rubric`, `Criterion`, `PipelineEvent`, `LintRule`, `ArtifactGenerator`, `PluginError`, `CatalogAdapter`, `node_line`, `format_duration`, `API_VERSION` | The rest |

**Read, never write.** The contexts hold the factory's own objects. Nothing stops a plugin from
mutating them, and one that does breaks determinism for every check after it. Treat everything
as read-only; take a copy (`ast.copy()`) before transforming anything.

**One import.** The loader parses a user plugin's source and raises `PluginError`, naming the
file and line, for any `dpf.*` import other than `dpf.plugins` (`import dpf.x`, `from dpf.x import
y`, `from dpf import x`, and string literals passed to `import_module` / `__import__`). It does not
catch a module name built at runtime or a helper module the plugin imports; it guards against
accidents. Built-in plugins may also import factory helpers that are not in the API (codegen, the
SQL analysis internals, the runtime); `PUBLIC_ONLY` lists the ones that don't.

**API version.** Every plugin sets `DPF_API_VERSION = 2`, and the factory requires an exact match.
The version changes only when something in `dpf.plugins.__all__` changes incompatibly.

**Duplicates.** Registering an id that already exists (a gate, lint rule, rule doc, catalog
adapter, artifact, or rubric) raises `PluginError` naming both plugins. Prefix your ids (`bank.`,
`BANK001`). `override: true` on a plugin entry lets that plugin replace earlier registrations,
built-ins included. Hooks always append.

## Extension points

| Extension point | You implement | You register with | It must guarantee |
| --- | --- | --- | --- |
| Gate | Subclass `Gate`: `id`, `run(ctx) -> GateOutcome \| Iterable[Finding]` | `add_gate(GateClass)` | Same inputs, same findings (for `kind = DETERMINISTIC`). No side effects. A raise becomes `ERRORED` (`GATE000`), not a crash. |
| Lint rule | `fn(LintContext) -> Iterable[Finding]` | `add_lint_rule(rule_id, fn, doc=None)` | Pure and deterministic; runs once per model inside `sql.lint`. |
| Rule docs | `RuleDoc(id, summary, explanation, fix)` | `add_rule_doc(doc)` | One doc per rule id. Shown by `dpf done --explain RULE`. |
| Catalog adapter | `fn(name, options, root) -> SourceCatalog` | `add_catalog_adapter(name, fn)` | Deterministic; read-only. Used by `catalogs: {x: {adapter: name, ...}}`. |
| Artifact | `fn(ArtifactContext) -> {relative path: content}` | `add_artifact(name, fn)` | Deterministic (`codegen.verify` checks); added to every bundle; cannot overwrite `01_`-`04_` or `manifest.json`. |
| Rubric | `Rubric(id, title, instructions, criteria)` | `add_rubric(rubric)` | Static data, for the `review` plugin's `rubrics` option. |
| Hook | `fn(GateResult)` or `fn(PipelineRun)` | `add_hook(PipelineEvent.X, fn)` | Observes only. It gets a private copy; if it raises, the run goes on and the error is a `HOOK001` warning. |

Gate class attributes:

| Attribute | Default | Meaning |
| --- | --- | --- |
| `id` | required | Unique gate id, as shown in results and selected with `dpf lint -g`. |
| `summary` | `""` | One line about the gate. |
| `kind` | `DETERMINISTIC` | `DETERMINISTIC`, `EXTERNAL` (outside tooling), `RUNTIME` (runs the bundle), or `AGENTIC`. `dpf lint` skips `RUNTIME` and `AGENTIC` gates; `dpf done` runs all. |
| `needs` | `()` | Ids of gates registered earlier. If one failed, errored, or is blocked, this gate is `blocked` (`GATE001`). Needing an unregistered gate is a `PluginError`. |

Options reach a gate through `register`: validate them with a pydantic model so typos fail at
load, and build the gate class from them. The banking plugin does this:

```python
class BankOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    money_suffixes: list[str] = ["_balance", "_amount"]


def money_is_decimal_gate(suffixes: list[str]) -> type[Gate]:
    money = tuple(suffixes)

    class MoneyIsDecimalGate(Gate):
        id = "bank.money_is_decimal"

        def run(self, ctx: GateContext) -> Iterator[Finding]:
            for name, output in sorted(ctx.product.contract.outputs.items()):
                for column in output.columns:
                    if column.name.endswith(money) and not column.type.startswith("DECIMAL"):
                        yield ctx.finding("BANK002", f"{name}.{column.name} is {column.type}")

    return MoneyIsDecimalGate


def register(registry: Registry, options: dict) -> None:
    config = BankOptions.model_validate(options)
    registry.add_gate(money_is_decimal_gate(config.money_suffixes))
    registry.add_lint_rule("bank.no_sensitive_names", no_sensitive_names, RuleDoc("BANK001", "..."))
    registry.add_artifact("masked_views", masked_views)
    registry.add_rubric(FAIR_LENDING)
```

## Where plugins come from

1. **Local file**: `- path: plugins/bank_policy.py` (relative to the project root). Scaffold one with
   `dpf init --plugin <name>`, which writes a working lint rule and prints the entry to add.
2. **Importable module**: `- module: acme_dpf_rules`, imported with `importlib`.
3. **Entry point**: a pip-installed package declaring
   `[project.entry-points."dpf.plugins"] acme = "acme_dpf_rules"`. Entry points get empty options and
   are named `entry-point:<name>`. `entry_points: false` in `factory.yaml` ignores them.
4. **Built-in**: `- builtin: <name>`, options only (see above).

## External tools: the `command` plugin

Any executable, in any language, as a gate. Each entry under the plugin's options is one gate:

| Key | Default | Meaning |
| --- | --- | --- |
| `run` | required | argv list, or a string split with `shlex`. No shell; it runs from the project root. |
| `timeout_seconds` | `120` | A timeout is `EXT002`. |
| `rule` | `EXT001` | Rule id of the finding a non-zero exit produces. |

Placeholders in `run`: `{product}`, `{product_dir}`, `{bundle_dir}`, `{version}`. The product's
bundle is written to `target/<env>/<product>/` first. Exit 0 passes; any other exit is one error
finding containing the last 2000 characters of the tool's output. A tool that cannot start or
times out is `EXT002`.

## Model review: the `review` plugin

A stub for agent review: each `review.<rubric>` gate checks that its rubric exists and reports a
skipped result (`REVIEW001`, info). It never passes and never fails a run; `dpf done` lists it as
`[-] Agent review: stub, not run`, uncounted. An unknown rubric makes the gate error, which is an
open item.

## How `dpf done` groups gates

`sql.lint`, `sql.fluff`, `grain.proof`, `contract.schema` and `contract.consumers` are "Lint
clean"; `docs.*` is "Docs complete"; `lineage.policy` is "PII classified"; `sla.budget` is "SLA and
monitors"; `codegen.verify` is "Bundle up to date"; any `RUNTIME` gate is "Tests pass"; any
`AGENTIC` gate is "Agent review". Every other gate, including your plugin's and `command` gates, is
"Custom rules", so a plugin gate never disappears from the checklist. A crashing gate is an open
item. Give each finding a `hint`: it is what `dpf done` prints as the fix.
