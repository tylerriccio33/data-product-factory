"""The plugins that ship with dpf. Each is a module with `register(registry, options)`, loaded
through the same `Registry` as a user plugin, and every one of them is always on.

A `plugins:` entry `{builtin: <name>, options: {...}}` in factory.yaml gives a built-in its options;
it does not load it a second time. Built-ins cannot be turned off: change a rule's severity under
`severity:` instead.

To add a built-in: write `dpf/plugins/builtin/<name>.py` and add `<name>` to BUILTINS. Order
matters only for `Gate.needs` (a gate can need only gates registered before it). If the module
imports nothing but `dpf.plugins`, add it to PUBLIC_ONLY too.
"""

BUILTINS = (
    "core",  # the yaml catalog adapter, bundle artifacts, framework rules
    "sql_lint",  # sql.lint and every built-in SQL lint rule
    "contract",  # contract.schema, contract.consumers
    "codegen",  # codegen.verify
    "lineage",  # lineage.policy
    "grain",  # grain.proof
    "sla",  # sla.budget
    "docs",  # docs.coverage, docs.examples
    "fluff",  # sql.fluff
    "runtime",  # runtime.duckdb (dpf done and dpf test, never dpf lint)
    "command",  # one gate per external command in its options
    "review",  # the agent review stub: one gate per rubric in its options
)

# Built-ins that import only `dpf.plugins`, exactly like a user plugin. The others may also import
# factory helpers (codegen, the SQL analysis, the runtime) that are not part of the plugin API;
# that is the whole internals boundary. tests/test_plugin_boundary.py checks this list.
PUBLIC_ONLY = frozenset({"sla", "fluff", "review"})
