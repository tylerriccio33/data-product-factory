"""Static type inference for query outputs, without a database.

Deliberately modest. It returns a type only where Trino's answer is certain: column references,
casts, literals, and a few functions with fixed return types. Everything else is None, which the
contract gate turns into "add an explicit CAST", so authors make every published type provable.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from sqlglot import exp
from sqlglot.errors import ParseError
from sqlglot.optimizer.scope import Scope, build_scope

TableTypes = Callable[[str], dict[str, str | None]]

INTEGER_TYPES = {"TINYINT", "SMALLINT", "INTEGER", "BIGINT"}
_BIGINT_FUNCTIONS = (exp.Count, exp.CountIf, exp.ApproxDistinct, exp.DateDiff)
_SAME_AS_INPUT = (exp.Max, exp.Min)
_DECIMAL = re.compile(r"^DECIMAL\((\d+), ?(\d+)\)$")


def canonical_type(declared: str) -> str:
    """Normalize a type's spelling, e.g. int -> INTEGER, decimal(18, 2) -> DECIMAL(18, 2)."""
    try:
        return exp.DataType.build(declared, dialect="trino").sql(dialect="trino").upper()
    except (ParseError, ValueError):
        return declared.upper()


def is_integer(type_: str | None) -> bool:
    return type_ in INTEGER_TYPES


def _fqn(table: exp.Table) -> str:
    return ".".join(p for p in (table.catalog, table.db, table.name) if p)


def _projection_type(scope: Scope, name: str, tables: TableTypes) -> str | None:
    expression = scope.expression
    if isinstance(expression, exp.SetOperation):
        found = {_projection_type(union, name, tables) for union in scope.set_operation_scopes}
        return found.pop() if len(found) == 1 else None
    if isinstance(expression, exp.Select):
        for projection in expression.selects:
            if projection.alias_or_name == name:
                return infer_type(scope, projection, tables)
    return None


def _aggregate_type(scope: Scope, node: exp.Sum | exp.Avg, tables: TableTypes) -> str | None:
    """Trino: SUM(decimal(p,s)) is decimal(38,s), SUM(integer type) is bigint, AVG keeps decimal."""
    argument = infer_type(scope, node.this, tables)
    if argument is None:
        return None
    if isinstance(node, exp.Sum) and is_integer(argument):
        return "BIGINT"
    if match := _DECIMAL.match(argument):
        return f"DECIMAL(38, {match[2]})" if isinstance(node, exp.Sum) else argument
    return None


def infer_type(scope: Scope, node: exp.Expr, tables: TableTypes) -> str | None:
    match node:
        case exp.Alias() | exp.Paren():
            return infer_type(scope, node.this, tables)
        case exp.Cast():  # TryCast is a subclass of Cast
            return canonical_type(node.to.sql(dialect="trino"))
        case exp.Column():
            source = scope.sources.get(node.table)
            if isinstance(source, exp.Table):
                return tables(_fqn(source)).get(node.name)
            if isinstance(source, Scope):
                return _projection_type(source, node.name, tables)
            return None
        case exp.Literal():
            if node.is_string:
                return "VARCHAR"
            return "INTEGER" if node.is_int else None
        case exp.Boolean():
            return "BOOLEAN"
        case exp.Coalesce():
            known = [infer_type(scope, node.this, tables)]
            known += [infer_type(scope, e, tables) for e in node.expressions]
            distinct = {k for k in known if k is not None}
            return distinct.pop() if len(distinct) == 1 and None not in known else None
        case exp.Case():
            branches = [infer_type(scope, i.args["true"], tables) for i in node.args["ifs"]]
            if node.args.get("default") is not None:
                branches.append(infer_type(scope, node.args["default"], tables))
            distinct = {b for b in branches if b is not None}
            return distinct.pop() if len(distinct) == 1 and None not in branches else None
        case exp.And() | exp.Or() | exp.Not() | exp.EQ() | exp.NEQ() | exp.GT() | exp.GTE():
            return "BOOLEAN"
        case exp.LT() | exp.LTE() | exp.Is() | exp.In() | exp.Between() | exp.Like():
            return "BOOLEAN"
        case exp.Sum() | exp.Avg():
            return _aggregate_type(scope, node, tables)
        case _ if isinstance(node, _BIGINT_FUNCTIONS):
            return "BIGINT"
        case _ if isinstance(node, _SAME_AS_INPUT):
            return infer_type(scope, node.this, tables)
    return None


def infer_output_types(qualified: exp.Query, tables: TableTypes) -> dict[str, str | None]:
    root = build_scope(qualified)
    if root is None:
        return {}
    return {name: _projection_type(root, name, tables) for name in qualified.named_selects}
