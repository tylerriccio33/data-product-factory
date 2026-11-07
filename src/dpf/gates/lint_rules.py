"""Built-in SQL lint rules. Each one runs per model inside the sql.lint gate."""

from __future__ import annotations

from collections.abc import Iterator

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope

from dpf.findings import Finding, Severity
from dpf.plugins.api import CoreLintContext, RuleDoc
from dpf.plugins.registry import Registry
from dpf.sql.analysis import (
    cte_names,
    is_table_function,
    node_line,
    table_keys_for,
    table_types_for,
)
from dpf.sql.grain import _bound_columns, _equality_pairs, _join_alias, _source_keys
from dpf.sql.types import INTEGER_TYPES, infer_type, is_integer

VOLATILE_NODES = (exp.CurrentTimestamp, exp.CurrentDate, exp.CurrentTime, exp.Rand, exp.Uuid)
VOLATILE_NAMES = {"now", "random", "rand", "uuid", "localtimestamp", "localtime"}


def _finding(ctx: CoreLintContext, rule: str, message: str, node=None, hint=None, severity=None):
    return Finding(
        rule=rule,
        severity=severity or Severity.ERROR,
        message=f"{message} (in model {ctx.model.model.name})",
        file=ctx.model.model.path,
        line=node_line(node) if node is not None else None,
        hint=hint,
    )


def references(ctx: CoreLintContext) -> Iterator[Finding]:
    assert ctx.model.ast is not None
    spec = ctx.product.spec.consumes
    declared_sources = set(spec.sources)
    declared_products = set(spec.products)
    for ref in ctx.model.refs:
        location = Finding(
            rule="SQL004",
            severity=Severity.ERROR,
            message="",
            file=ctx.model.model.path,
            line=ref.line,
        )
        if ref.kind == "invalid":
            yield location.model_copy(
                update={
                    "message": f"Invalid table reference {ref.name!r}",
                    "hint": "Use source.<catalog>.<table>, product.<product>.<output>, or a "
                    "sibling model's bare name.",
                }
            )
        elif ref.kind == "model" and ref.name not in ctx.product.models:
            yield location.model_copy(
                update={
                    "message": f"Unknown model {ref.name!r}",
                    "hint": "Sibling models are the files in this product's models/ directory.",
                }
            )
        elif ref.kind == "source":
            if ctx.project.source_table(ref.dependency) is None:
                yield location.model_copy(
                    update={
                        "message": f"Unknown source table {ref.logical}",
                        "hint": f"Add table {ref.dependency.split('.')[-1]!r} to "
                        f"catalogs/{ref.dependency.split('.')[0]}.yaml, and list that catalog "
                        "under `catalogs:` in factory.yaml.",
                    }
                )
            elif ref.dependency not in declared_sources:
                yield location.model_copy(
                    update={
                        "rule": "SQL006",
                        "message": f"{ref.logical} is used but not declared in consumes.sources",
                        "hint": f"Add {ref.dependency} to consumes.sources in product.yaml.",
                    }
                )
        elif ref.kind == "product":
            upstream = ctx.project.products.get(ref.namespace)
            if upstream is None or ref.name not in upstream.contract.outputs:
                yield location.model_copy(
                    update={"message": f"Unknown product output {ref.logical}"}
                )
            elif ref.namespace not in declared_products:
                yield location.model_copy(
                    update={
                        "rule": "SQL006",
                        "message": f"{ref.logical} is used but not declared in consumes.products",
                        "hint": f"Add {ref.namespace} to consumes.products.",
                    }
                )


def table_functions(ctx: CoreLintContext) -> Iterator[Finding]:
    assert ctx.model.ast is not None
    for table in ctx.model.ast.find_all(exp.Table):
        if is_table_function(table):
            yield _finding(
                ctx,
                "SQL005",
                f"Models may not read through table functions: {table.sql(dialect='trino')}",
                table,
                "Register the data as a table in a source catalog.",
            )


def volatile_functions(ctx: CoreLintContext) -> Iterator[Finding]:
    assert ctx.model.ast is not None
    for node in ctx.model.ast.walk():
        name = node.name.lower() if isinstance(node, exp.Anonymous) else ""
        if isinstance(node, VOLATILE_NODES) or name in VOLATILE_NAMES:
            yield _finding(
                ctx,
                "SQL008",
                f"Volatile function makes the product irreproducible: {node.sql(dialect='trino')}",
                node,
                "Use dpf_as_of() for the logical clock. Replace randomness with a hash.",
            )


def select_star(ctx: CoreLintContext) -> Iterator[Finding]:
    ast = ctx.model.ast
    if ctx.model.model.name not in ctx.product.contract.outputs or ast is None:
        return
    if isinstance(ast, exp.Select) and any(p.is_star for p in ast.selects):
        yield _finding(
            ctx,
            "SQL009",
            "A published model must list its columns explicitly",
            ast,
            "An upstream column addition must not silently change this product's shape.",
        )


def order_sensitive(ctx: CoreLintContext) -> Iterator[Finding]:
    assert ctx.model.ast is not None
    for window in ctx.model.ast.find_all(exp.Window):
        if isinstance(window.this, exp.RowNumber) and not window.args.get("order"):
            yield _finding(
                ctx,
                "SQL012",
                "ROW_NUMBER() without ORDER BY assigns numbers arbitrarily",
                window,
                "Order by columns that are unique within the partition.",
            )
    for node in ctx.model.ast.find_all(exp.AnyValue, exp.First, exp.Last):
        if not node.find_ancestor(exp.Window) and not node.find(exp.Order):
            yield _finding(
                ctx,
                "SQL012",
                f"{node.sql(dialect='trino')} picks an arbitrary row",
                node,
                "Use max_by()/min_by() with a total ordering, or an explicit aggregate.",
            )


def unmodeled_needs_cast(ctx: CoreLintContext) -> Iterator[Finding]:
    ast = ctx.model.ast
    if ast is None:
        return
    unmodeled = [
        ref
        for ref in ctx.model.refs
        if ref.kind == "source"
        and (table := ctx.project.source_table(ref.dependency)) is not None
        and not table.modeled
    ]
    if not unmodeled:
        return
    if not ctx.model.model.name.startswith("stg_"):
        yield _finding(
            ctx,
            "SQL013",
            f"Unmodeled source {unmodeled[0].logical} may only be read by a stg_ model",
            ast,
            "Add a stg_<name> model that types the raw data, and build on top of that.",
        )
    if isinstance(ast, exp.Select):
        for projection in ast.selects:
            inner = projection.unalias()
            if not isinstance(inner, exp.Cast):
                yield _finding(
                    ctx,
                    "SQL013",
                    f"Column {projection.alias_or_name!r} from an unmodeled source needs an "
                    "explicit type",
                    projection,
                    "Use TRY_CAST(col AS type) AS col, since inferred types can drift.",
                )


def cte_shadowing(ctx: CoreLintContext) -> Iterator[Finding]:
    assert ctx.model.ast is not None
    for name in sorted(cte_names(ctx.model.ast) & set(ctx.product.models)):
        yield _finding(ctx, "SQL014", f"CTE {name!r} shadows a sibling model of the same name")


def risky_joins(ctx: CoreLintContext) -> Iterator[Finding]:
    assert ctx.model.ast is not None
    for join in ctx.model.ast.find_all(exp.Join):
        kind = (join.kind or "").upper()
        if (
            kind == "CROSS"
            or join.args.get("method", "") == "NATURAL"
            or (not join.args.get("on") and not join.args.get("using"))
        ):
            yield _finding(
                ctx,
                "SQL015",
                f"Join has no explicit condition: {' '.join(join.sql(dialect='trino').split())}",
                join,
                "Spell out the ON condition, or filter the join explicitly.",
                Severity.WARNING,
            )


def _select_scopes(ctx: CoreLintContext) -> Iterator[tuple[Scope, exp.Select]]:
    if ctx.model.qualified is None:
        return
    for scope in traverse_scope(ctx.model.qualified):
        if isinstance(scope.expression, exp.Select):
            yield scope, scope.expression


def where_cancels_left_join(ctx: CoreLintContext) -> Iterator[Finding]:
    for _, select in _select_scopes(ctx):
        where = select.args.get("where")
        if where is None:
            continue
        outer = {
            alias
            for join in select.args.get("joins") or []
            if (join.side or "").upper() == "LEFT" and (alias := _join_alias(join))
        }
        for column in where.find_all(exp.Column):
            if column.table not in outer:
                continue
            # These predicates deliberately keep or handle the join's NULL rows.
            if column.find_ancestor(exp.Is, exp.Coalesce, exp.Case, exp.Or):
                continue
            yield _finding(
                ctx,
                "SEM001",
                f"WHERE on {column.sql(dialect='trino')} turns the LEFT JOIN into an INNER JOIN, "
                "dropping unmatched rows",
                column,
                "Move the predicate into the ON clause.",
            )


def not_in_nullable(ctx: CoreLintContext) -> Iterator[Finding]:
    if ctx.model.qualified is None:
        return
    for node in ctx.model.qualified.find_all(exp.Not):
        inner = node.this
        if not isinstance(inner, exp.In) or inner.args.get("query") is None:
            continue
        subquery = inner.args["query"]
        where = subquery.find(exp.Where)
        guarded = where is not None and any(
            isinstance(n.this, exp.Is) and isinstance(n.this.expression, exp.Null)
            for n in where.find_all(exp.Not)
        )
        if not guarded:
            yield _finding(
                ctx,
                "SEM002",
                "NOT IN over a subquery returns no rows if the subquery yields any NULL",
                node,
                "Use NOT EXISTS, or add WHERE col IS NOT NULL to the subquery.",
                Severity.WARNING,
            )


def join_key_types(ctx: CoreLintContext) -> Iterator[Finding]:
    tables = table_types_for(ctx.project, ctx.analysis.models)
    for scope, select in _select_scopes(ctx):
        for join in select.args.get("joins") or []:
            for left, right in _equality_pairs(join.args.get("on")):
                left_type = infer_type(scope, left, tables)
                right_type = infer_type(scope, right, tables)
                if left_type and right_type and left_type != right_type:
                    both_int = left_type in INTEGER_TYPES and right_type in INTEGER_TYPES
                    if both_int:
                        continue
                    yield _finding(
                        ctx,
                        "SEM003",
                        f"Join compares {left.sql(dialect='trino')} ({left_type}) with "
                        f"{right.sql(dialect='trino')} ({right_type})",
                        join,
                        "CAST both sides to the same type.",
                    )


def fanout_aggregates(ctx: CoreLintContext) -> Iterator[Finding]:
    """A chasm trap: SUM(a.x) after a join that repeats each row of a."""
    keys = table_keys_for(ctx.project, ctx.analysis.models)
    for scope, select in _select_scopes(ctx):
        joins = select.args.get("joins") or []
        from_clause = select.args.get("from_") or select.args.get("from")
        if not joins or from_clause is None:
            continue
        base = from_clause.this.alias_or_name
        aliases = [base, *(a for j in joins if (a := _join_alias(j)))]
        # alias -> the relations that can repeat its rows
        inflated_by: dict[str, set[str]] = {alias: set() for alias in aliases}
        for join in joins:
            right = _join_alias(join)
            if right is None:
                continue
            on = join.args.get("on")
            right_keys = _source_keys(scope, right, keys)
            if not any(key <= _bound_columns(on, right) for key in right_keys):
                for alias in aliases:
                    if alias != right:
                        inflated_by[alias].add(right)
            others = {
                column.table
                for pair in _equality_pairs(on)
                for column in pair
                if column.table != right
            }
            for other in others:
                other_keys = _source_keys(scope, other, keys)
                if not any(key <= _bound_columns(on, other) for key in other_keys):
                    inflated_by[right].add(other)
        for aggregate in select.find_all(exp.Sum, exp.Avg, exp.Count):
            if aggregate.find(exp.Distinct) or aggregate.find_ancestor(exp.Subquery) not in (
                None,
                select.parent,
            ):
                continue
            tables = {c.table for c in aggregate.find_all(exp.Column)}
            for table in sorted(tables):
                culprits = inflated_by.get(table)
                if culprits:
                    yield _finding(
                        ctx,
                        "SEM004",
                        f"{aggregate.sql(dialect='trino')} is inflated: the join to "
                        f"{', '.join(sorted(culprits))} repeats rows of {table}",
                        aggregate,
                        "Aggregate the many side down to the join key in a CTE first.",
                    )


def null_comparison(ctx: CoreLintContext) -> Iterator[Finding]:
    assert ctx.model.ast is not None
    for node in ctx.model.ast.find_all(exp.EQ, exp.NEQ):
        if isinstance(node.left, exp.Null) or isinstance(node.right, exp.Null):
            yield _finding(
                ctx,
                "SEM005",
                f"{node.sql(dialect='trino')} is never true",
                node,
                "Use IS NULL or IS NOT NULL.",
            )


def integer_division(ctx: CoreLintContext) -> Iterator[Finding]:
    tables = table_types_for(ctx.project, ctx.analysis.models)
    for scope, select in _select_scopes(ctx):
        for division in select.find_all(exp.Div):
            left = infer_type(scope, division.left, tables)
            right = infer_type(scope, division.right, tables)
            if is_integer(left) and is_integer(right):
                yield _finding(
                    ctx,
                    "TRINO001",
                    f"{division.sql(dialect='trino')} is integer division, which truncates",
                    division,
                    "Cast the numerator: CAST(a AS DOUBLE) / b.",
                )


def temporal_string_compare(ctx: CoreLintContext) -> Iterator[Finding]:
    tables = table_types_for(ctx.project, ctx.analysis.models)
    for scope, select in _select_scopes(ctx):
        for node in select.find_all(exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE):
            for column_side, other in ((node.left, node.right), (node.right, node.left)):
                if not isinstance(other, exp.Literal) or not other.is_string:
                    continue
                if not isinstance(column_side, exp.Column):
                    continue
                type_ = infer_type(scope, column_side, tables) or ""
                if type_.startswith(("DATE", "TIMESTAMP")):
                    yield _finding(
                        ctx,
                        "TRINO002",
                        f"{node.sql(dialect='trino')} compares {type_} with a string, which "
                        "Trino rejects",
                        node,
                        "Use a typed literal, e.g. DATE '2025-01-31'.",
                    )


def ungrouped_columns(ctx: CoreLintContext) -> Iterator[Finding]:
    for _, select in _select_scopes(ctx):
        group = select.args.get("group")
        if group is None or group.args.get("all"):
            continue
        grouped = list(group.expressions)
        for projection in select.selects:
            inner = projection.unalias()
            if inner in grouped or inner.find(exp.AggFunc, exp.Window):
                continue
            for column in inner.find_all(exp.Column):
                if column not in grouped and not any(
                    column in g.find_all(exp.Column) for g in grouped
                ):
                    yield _finding(
                        ctx,
                        "TRINO003",
                        f"{column.sql(dialect='trino')} is neither grouped nor aggregated",
                        column,
                        "Add it to GROUP BY, or aggregate it.",
                    )


BUILTIN_RULES = {
    "references": references,
    "table_functions": table_functions,
    "volatile_functions": volatile_functions,
    "select_star": select_star,
    "order_sensitive": order_sensitive,
    "unmodeled_needs_cast": unmodeled_needs_cast,
    "cte_shadowing": cte_shadowing,
    "risky_joins": risky_joins,
    "where_cancels_left_join": where_cancels_left_join,
    "not_in_nullable": not_in_nullable,
    "join_key_types": join_key_types,
    "fanout_aggregates": fanout_aggregates,
    "null_comparison": null_comparison,
    "integer_division": integer_division,
    "temporal_string_compare": temporal_string_compare,
    "ungrouped_columns": ungrouped_columns,
}

RULE_DOCS = [
    RuleDoc(
        "GATE000",
        "A gate crashed",
        "This says nothing about the product, but it can't pass until the gate can run.",
        "Read the exception in the finding, then fix the gate or its inputs.",
    ),
    RuleDoc(
        "HOOK001",
        "A plugin hook raised an exception",
        "Hooks only observe, so the run is unaffected. The problem is reported as a warning.",
        "Fix or remove the hook in the named plugin.",
    ),
    RuleDoc("GATE001", "A gate was held back because something it depends on did not pass"),
    RuleDoc("LOAD001", "A required product file is missing", fix="See `dpf init`."),
    RuleDoc("LOAD002", "A YAML file does not match its schema", fix="Fix the named field."),
    RuleDoc("LOAD003", "A YAML file does not parse"),
    RuleDoc("LOAD004", "product.yaml's name differs from its directory"),
    RuleDoc("LOAD005", "Products depend on each other in a cycle"),
    RuleDoc("SQL001", "A model does not parse as Trino SQL"),
    RuleDoc(
        "SQL002",
        "A model is not a single SELECT",
        "The factory generates all DDL and DML from the contract. Models only describe data.",
        "Remove the DDL/DML and keep the query.",
    ),
    RuleDoc("SQL003", "Models in a product depend on each other in a cycle"),
    RuleDoc(
        "SQL004",
        "A table reference does not resolve",
        "Valid names are source.<catalog>.<table>, product.<product>.<output>, and sibling "
        "models. Logical names are what make the generated SQL relocatable.",
    ),
    RuleDoc(
        "SQL005",
        "A model reads through a table function",
        "Table functions hide a dependency from the catalog, lineage, and contract.",
        "Register the data in a source catalog.",
    ),
    RuleDoc("SQL006", "A dependency is used in SQL but not declared in product.yaml"),
    RuleDoc("SQL007", "A dependency is declared in product.yaml but not used in SQL"),
    RuleDoc(
        "SQL008",
        "A model uses a volatile function",
        "Now(), random() and friends make output differ between runs of identical inputs, so "
        "nothing about the product can be proven.",
        "Use dpf_as_of() for time. Codegen renders it as this environment's clock.",
    ),
    RuleDoc("SQL009", "A published model uses SELECT *"),
    RuleDoc("SQL010", "A column does not resolve against the catalog or upstream contract"),
    RuleDoc(
        "SQL011",
        "A model could not be statically analyzed",
        "Column resolution failed in a way no other rule names, so the semantic rules can't "
        "check the model. It is an error: an unanalyzed model is never a pass.",
        "Simplify the query, or split it into smaller models.",
    ),
    RuleDoc("SQL012", "A query depends on arbitrary row order"),
    RuleDoc(
        "SQL013",
        "Unmodeled data is used without an explicit typed staging layer",
        "Inferred schemas drift when the raw data changes, so products must pin types.",
        "Read it in a stg_ model where every column is CAST or TRY_CAST.",
    ),
    RuleDoc("SQL014", "A CTE shadows a sibling model"),
    RuleDoc("SQL015", "A join has no explicit condition"),
    RuleDoc("CG001", "Generated output differs between identical compilations"),
    RuleDoc("CG002", "A generated statement does not parse as Trino SQL"),
    RuleDoc("CG003", "Generated SQL touches a table outside the product's declared footprint"),
    RuleDoc("CG004", "A contract guarantee has no generated check"),
    RuleDoc("CG005", "A contract's physical layout refers to an unknown column"),
    RuleDoc("CONTRACT001", "A contract output has no model, or the contract declares none"),
    RuleDoc("CONTRACT002", "Model columns differ from the contract", fix="`dpf sync`."),
    RuleDoc("CONTRACT003", "A model column's type differs from the contract"),
    RuleDoc(
        "CONTRACT004",
        "A published column's type cannot be proven statically",
        "With no database to ask, types are only inferred where Trino's answer is certain.",
        "Wrap the expression in CAST(... AS <type>).",
    ),
    RuleDoc("CONTRACT005", "A grain column is missing from the contract or nullable"),
    RuleDoc(
        "CONTRACT006",
        "A non-nullable column comes unprotected from the outer side of a join",
        fix="Wrap it in COALESCE, or mark it nullable.",
    ),
    RuleDoc("CONTRACT007", "A custom check does not bind against the outputs"),
    RuleDoc(
        "GRAIN001",
        "The contract's grain could not be proven from the SQL",
        "The prover follows GROUP BY, DISTINCT, a row_number() subquery filtered to rn = 1, and "
        "to-one joins on a "
        "known key. A join on anything else may fan out rows.",
        "Aggregate before joining, or add a primary_key to the source catalog.",
    ),
    RuleDoc(
        "LINEAGE001",
        "A tagged source column reaches an output classified less sensitive than its tag",
        "Lineage follows renames, CASTs, hashes, CASE, concatenation, aggregates, subqueries, "
        "CTEs, UNION branches, UNNEST, sibling models, and consumed products. A source tagged "
        "pii needs classification pii (or restricted) on every output column that is computed "
        "from it, including one that only uses it in a CASE condition.",
        "Set the contract classification to the tag, or stop selecting the column.",
    ),
    RuleDoc("LINEAGE002", "A column with a forbidden tag reaches an output"),
    RuleDoc(
        "LINEAGE003",
        "A product weakens a pii or restricted classification from its upstream product",
    ),
    RuleDoc(
        "LINEAGE004",
        "A tagged source column only shapes which rows exist (WHERE, JOIN, GROUP BY, HAVING)",
        "The column never appears in an output's value, so this is a warning, not an error. "
        "Row counts and groupings can still reveal it, for example a filter on one person.",
        "Confirm the output cannot be used to infer the column, or classify the output at "
        "least as sensitive as the tag.",
    ),
    RuleDoc(
        "MON001",
        "A contract SLA or source freshness promise has no generated monitor",
        "Each output's freshness SLA and each consumed source with a freshness_sla must have a "
        "monitor in monitors.json. The monitors artifact is on by default.",
        "Add `monitors` to `artifacts` in factory.yaml.",
    ),
    RuleDoc("SLA001", "The freshness SLA is shorter than the build schedule"),
    RuleDoc(
        "SLA002",
        "The freshness SLA cannot be met given its inputs",
        "The promised freshness must cover input staleness plus the wait for the next build.",
    ),
    RuleDoc("SLA003", "An input declares no freshness SLA, so the budget is unprovable"),
    RuleDoc("DOC001", "docs/README.md is missing"),
    RuleDoc("DOC002", "The README lacks a required section"),
    RuleDoc("DOC003", "A column or output is undocumented"),
    RuleDoc("DOC004", "The README mentions a column that doesn't exist"),
    RuleDoc("DOC005", "Too few use cases are declared for this to be a data product"),
    RuleDoc(
        "DOC006",
        "A scaffold placeholder is still in product.yaml, contract.yaml, the README, or an "
        "example catalog the product consumes",
        "`dpf init` fills these files with text marked TODO(dpf), including an example source "
        "catalog. Leaving any of it means the product is not finished. Only that marker counts: "
        "ordinary prose that mentions TODO does not. Placeholder use cases do not satisfy DOC005.",
        "Replace each TODO(dpf) text with real content. For the example catalog, write the real "
        "catalog (or delete the TODO note once the example is real) and replace its fixture.",
    ),
    RuleDoc("DOC010", "A SQL example in the README doesn't work"),
    RuleDoc("CONSUMER002", "A consumer reads a column this contract no longer offers"),
    RuleDoc("REVIEW001", "Agent reviews are not implemented: this step reported nothing"),
    RuleDoc(
        "SEM001",
        "A WHERE clause cancels a LEFT JOIN",
        "A filter on the outer table's column removes the NULL rows, so unmatched left rows are "
        "silently dropped and the join behaves as an INNER JOIN.",
        "Move the predicate into the ON clause, or use INNER JOIN if that's what is meant.",
    ),
    RuleDoc(
        "SEM002",
        "NOT IN over a subquery that may contain NULL",
        "If the subquery yields any NULL, NOT IN is never true and the query returns no rows.",
        "Use NOT EXISTS, or filter the subquery with IS NOT NULL.",
    ),
    RuleDoc(
        "SEM003",
        "A join compares columns of different types",
        "Implicit coercion can fail at runtime, or match in unexpected ways.",
        "CAST both sides to the same type.",
    ),
    RuleDoc(
        "SEM004",
        "An aggregate is inflated by a fan-out join",
        "When a join isn't to-one, each row on the other side is repeated once per match, so "
        "SUM, AVG, or COUNT of its columns is double counted.",
        "Aggregate the many side in a CTE down to the join key before joining.",
    ),
    RuleDoc("SEM005", "A comparison with = NULL or <> NULL is never true", fix="Use IS NULL."),
    RuleDoc(
        "TRINO001",
        "Integer division truncates in Trino",
        "In Trino, 1 / 2 is 0. Ratios computed this way are silently wrong.",
        "Cast the numerator: CAST(a AS DOUBLE) / b.",
    ),
    RuleDoc(
        "TRINO002",
        "A date or timestamp is compared with a string literal",
        "Trino doesn't coerce here, so the query fails when it reaches the cluster.",
        "Use a typed literal: DATE '2025-01-31'.",
    ),
    RuleDoc(
        "TRINO003",
        "A selected column is neither grouped nor aggregated",
        "Trino rejects this when the query reaches the cluster.",
        "Add it to GROUP BY, or aggregate it.",
    ),
    RuleDoc("EXT001", "An external gate reported a problem"),
    RuleDoc("EXT002", "An external gate failed to run or produced unreadable output"),
]


def register_lint_rules(registry: Registry) -> None:
    for name, rule in BUILTIN_RULES.items():
        registry.add_lint_rule(name, rule)
    for doc in RULE_DOCS:
        registry.add_rule_doc(doc)
