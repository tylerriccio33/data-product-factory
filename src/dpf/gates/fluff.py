"""sqlfluff style and format linting of hand-authored model files (the `sql.fluff` gate).

sqlglot-based rules in `sql.lint` own semantics. This gate only owns layout, casing and naming
style, on `products/<p>/models/*.sql`. It never sees generated bundles. Findings use the rule id
`FLUFF.<sqlfluff code>`, e.g. `FLUFF.LT01`, so waivers and severity overrides address them
like any other rule.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from dpf.findings import Finding
from dpf.plugins.api import CoreGateContext, Gate
from dpf.plugins.registry import Registry

CONFIG_FILE = ".sqlfluff"
DOCS_URL = "https://docs.sqlfluff.com/en/stable/reference/rules.html"

# Dropped because dpf already owns the topic, or because it cannot work on logical names:
#   references (RF*)  sqlfluff has no schema, and SQL004/SQL010 resolve names against the catalog
#   AM04  unknown result columns from SELECT *: SQL009/CONTRACT002 own star expansion
#   AM08  implicit cross join: SQL015 owns join conditions
#   CV05  `= NULL`: SEM005 proves it semantically
#   ST06  select-target order: its autofix reorders output columns, and order is contract
#   ST09  join operand order: its autofix swaps the sides of `a = b`, which is churn
DEFAULT_EXCLUDE = ["references", "AM04", "AM08", "CV05", "ST06", "ST09"]

# The demo's convention is two-space indent, 100 columns (matches ruff), lower-case Trino
# function names (the way Trino's docs and dpf_as_of() are written).
DEFAULTS: dict[str, Any] = {
    "core": {"exclude_rules": ",".join(DEFAULT_EXCLUDE), "max_line_length": 100},
    "indentation": {"indent_unit": "space", "tab_space_size": 2},
    "rules": {"capitalisation.functions": {"extended_capitalisation_policy": "lower"}},
}


class FluffConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Replaces the default exclusions (and any `exclude_rules` in .sqlfluff) when set.
    exclude_rules: list[str] | None = None
    # Restrict to these rules (codes, names or groups). Default: every rule not excluded.
    rules: list[str] | None = None
    max_line_length: int | None = None
    # Extra config file, relative to the project root, layered over `.sqlfluff`.
    config: str | None = None


def _config_files(root: Path, options: FluffConfig) -> list[Path]:
    paths = [root / CONFIG_FILE]
    if options.config:
        paths.append(root / options.config)
    return [p for p in paths if p.is_file()]


def build_config(root: Path, options: FluffConfig) -> Any:
    """Hermetic: defaults, then the project's `.sqlfluff`, then gate options. No user config."""
    from sqlfluff.core import FluffConfig as SqlfluffConfig
    from sqlfluff.core.config import load_config_file_as_dict
    from sqlfluff.core.config.loader import nested_combine

    layers: list[dict[str, Any]] = [DEFAULTS]
    layers += [load_config_file_as_dict(str(p)) for p in _config_files(root, options)]
    core: dict[str, Any] = {}
    if options.exclude_rules is not None:
        core["exclude_rules"] = ",".join(options.exclude_rules)
    if options.rules is not None:
        core["rules"] = ",".join(options.rules)
    if options.max_line_length is not None:
        core["max_line_length"] = options.max_line_length
    layers.append({"core": core})
    # dialect and templater are not configurable: the models are Trino with logical names, and
    # templating would hide the very text that dpf's own codegen rewrites.
    return SqlfluffConfig(
        configs=nested_combine(*layers), overrides={"dialect": "trino", "templater": "raw"}
    )


def lint_sql(config: Any, sql: str, path: str) -> list[Any]:
    from sqlfluff.core import Linter

    result = Linter(config=config).lint_string(sql, fname=path)
    return sorted(result.get_violations(), key=lambda v: (v.line_no, v.line_pos, v.rule_code()))


def fix_sql(config: Any, sql: str, path: str) -> str:
    from sqlfluff.core import Linter

    return Linter(config=config).lint_string(sql, fname=path, fix=True).fix_string()[0]


def _finding(ctx: CoreGateContext, model_name: str, path: str, violation: Any) -> Finding:
    code = violation.rule_code()
    parse_error = code in ("PRS", "TMP")
    return ctx.finding(
        f"FLUFF.{code}",
        f"{violation.desc()} (in model {model_name})"
        if not parse_error
        else f"sqlfluff cannot parse the model: {violation.desc()} (in model {model_name})",
        file=path,
        line=violation.line_no,
        hint=(
            "Fix the syntax. If it is valid Trino, add `-- noqa: PRS` or report it to sqlfluff."
            if parse_error
            else f"`dpf lint --fix` fixes many of these. Rule reference: {DOCS_URL}"
        ),
    ).model_copy(update={"column": violation.line_pos})


class FluffGate(Gate):
    id = "sql.fluff"
    summary = "sqlfluff style and format lint of the product's authored model files (Trino)"

    Config = FluffConfig

    def run(self, ctx: CoreGateContext) -> Iterator[Finding]:
        options: FluffConfig = ctx.config
        config = build_config(ctx.project.root, options)
        for name, model in ctx.product.models.items():
            for violation in lint_sql(config, model.sql, model.path):
                yield _finding(ctx, name, model.path, violation)


def register_fluff(registry: Registry) -> None:
    from dpf.plugins.api import RuleDoc

    registry.add_gate(FluffGate)
    registry.add_rule_doc(
        RuleDoc(
            "FLUFF.PRS",
            "sqlfluff cannot parse a model",
            "sqlfluff's Trino grammar rejected the file. This is separate from SQL001 (sqlglot): "
            "either parser can be the one that is wrong, but a model neither tool can read cannot "
            "be linted, so it fails rather than passing silently.",
            "Fix the syntax at the reported line and column.",
        )
    )
    registry.add_rule_doc(
        RuleDoc(
            "FLUFF.TMP",
            "sqlfluff could not template a model",
            "The raw templater is used, so this is rare.",
            "Fix the reported text.",
        )
    )
    registry.add_rule_doc(
        RuleDoc(
            "FLUFF.<code>",
            "A sqlfluff style rule, e.g. FLUFF.LT01 (layout), CP01 (capitalisation), AL (aliasing)",
            f"The suffix is the sqlfluff rule code; see {DOCS_URL}. Configure in .sqlfluff at the "
            "project root, or with `with:` options on the gate.",
            "`dpf lint --fix` autofixes most layout and capitalisation findings.",
        )
    )
