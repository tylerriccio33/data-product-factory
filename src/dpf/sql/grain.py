"""Static grain proofs: derive which column sets are provably unique in a query's output.

A published table's grain is the most important thing in its contract and the first thing a
bad join silently breaks. The prover is conservative: "unproven" means no proof was found, not
that the grain is wrong, and only a proof can pass the gate without a waiver.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, build_scope

Keys = set[frozenset[str]]
TableKeys = Callable[[str], Keys]


def _fqn(table: exp.Table) -> str:
    return ".".join(p for p in (table.catalog, table.db, table.name) if p)


def _unalias(expression: exp.Expr) -> exp.Expr:
    return expression.unalias() if isinstance(expression, exp.Alias) else expression


def _is_column(projection: exp.Expr, name: str, table: str) -> bool:
    inner = _unalias(projection)
    return isinstance(inner, exp.Column) and inner.name == name and inner.table == table


def _source_keys(scope: Scope, alias: str, table_keys: TableKeys) -> Keys:
    source = scope.sources.get(alias)
    if isinstance(source, exp.Table):
        return table_keys(_fqn(source))
    if isinstance(source, Scope):
        return _scope_keys(source, table_keys)
    return set()


def _equality_pairs(on: exp.Expr | None) -> list[tuple[exp.Column, exp.Column]]:
    """Column equalities that hold for every joined row, so only top-level AND terms count."""
    if on is None:
        return []
    pairs: list[tuple[exp.Column, exp.Column]] = []
    stack = [on]
    while stack:
        node = stack.pop()
        if isinstance(node, exp.Paren):
            stack.append(node.this)
        elif isinstance(node, exp.And):
            stack.extend([node.left, node.right])
        elif (
            isinstance(node, exp.EQ)
            and isinstance(node.left, exp.Column)
            and isinstance(node.right, exp.Column)
        ):
            pairs.append((node.left, node.right))
    return pairs


def _bound_columns(on: exp.Expr | None, alias: str) -> set[str]:
    """Columns of alias that the ON clause equates to a column of some other relation."""
    bound: set[str] = set()
    for left, right in _equality_pairs(on):
        if left.table == alias and right.table != alias:
            bound.add(left.name)
        if right.table == alias and left.table != alias:
            bound.add(right.name)
    return bound


def _join_alias(join: exp.Join) -> str | None:
    this = join.this
    return this.alias_or_name if isinstance(this, exp.Table | exp.Subquery) else None


def _relation_keys(select: exp.Select, scope: Scope, table_keys: TableKeys) -> dict[str, Keys]:
    """Keys of the FROM + JOIN relation, as {alias: keys}, or empty when a join can fan out."""
    from_clause = select.args.get("from_") or select.args.get("from")
    if from_clause is None:
        return {}
    base = from_clause.this
    if not isinstance(base, exp.Table | exp.Subquery):
        return {}
    alias = base.alias_or_name
    keys = {alias: _source_keys(scope, alias, table_keys)}
    for join in select.args.get("joins") or []:
        right = _join_alias(join)
        if right is None:
            return {}
        side = (join.side or "").upper()
        if join.kind and join.kind.upper() == "CROSS":
            return {}
        if side in {"RIGHT", "FULL"} or join.args.get("method"):
            return {}
        bound = _bound_columns(join.args.get("on"), right)
        right_keys = _source_keys(scope, right, table_keys)
        if not any(key <= bound for key in right_keys):
            return {}
    return keys


def _projection_name(select: exp.Select, target: exp.Expr) -> str | None:
    for projection in select.selects:
        if _unalias(projection) == target:
            return projection.alias_or_name
    return None


def _names_for(select: exp.Select, expressions: list[exp.Expr]) -> frozenset[str] | None:
    names = [_projection_name(select, expression) for expression in expressions]
    if any(name is None for name in names):
        return None
    return frozenset(name for name in names if name is not None)


def _group_keys(select: exp.Select) -> Keys:
    group = select.args.get("group")
    if group is None:
        return set()
    if group.args.get("all"):
        plain = [p for p in select.selects if not _unalias(p).find(exp.AggFunc)]
        return {frozenset(p.alias_or_name for p in plain)}
    names = _names_for(select, list(group.expressions))
    return {names} if names else set()


def _and_terms(condition: exp.Expr) -> Iterator[exp.Expr]:
    if isinstance(condition, exp.Paren):
        yield from _and_terms(condition.this)
    elif isinstance(condition, exp.And):
        yield from _and_terms(condition.left)
        yield from _and_terms(condition.right)
    else:
        yield condition


def _row_number_keys(select: exp.Select, scope: Scope) -> Keys:
    """Trino's dedupe idiom, as it has no QUALIFY:

    SELECT k, v FROM (SELECT k, v, row_number() OVER (PARTITION BY k ORDER BY t) AS rn ...)
    WHERE rn = 1
    """
    where = select.args.get("where")
    if where is None or select.args.get("joins"):
        return set()
    keys: Keys = set()
    for term in _and_terms(where.this):
        if not isinstance(term, exp.EQ):
            continue
        for column, value in ((term.left, term.right), (term.right, term.left)):
            if not isinstance(column, exp.Column) or not isinstance(value, exp.Literal):
                continue
            source = scope.sources.get(column.table)
            if value.this != "1" or not isinstance(source, Scope):
                continue
            inner = source.expression
            if not isinstance(inner, exp.Select):
                continue
            for projection in inner.selects:
                window = _unalias(projection)
                if (
                    projection.alias_or_name != column.name
                    or not isinstance(window, exp.Window)
                    or not isinstance(window.this, exp.RowNumber)
                ):
                    continue
                partition = _names_for(inner, list(window.args.get("partition_by") or []))
                if not partition:
                    continue
                outer = [
                    next(
                        (
                            p.alias_or_name
                            for p in select.selects
                            if _is_column(p, name, column.table)
                        ),
                        None,
                    )
                    for name in partition
                ]
                if all(outer):
                    keys.add(frozenset(name for name in outer if name))
    return keys


def _scope_keys(scope: Scope, table_keys: TableKeys) -> Keys:
    select = scope.expression
    if not isinstance(select, exp.Select):
        return set()
    keys = _group_keys(select) | _row_number_keys(select, scope)
    if select.args.get("distinct") is not None:
        keys.add(frozenset(p.alias_or_name for p in select.selects))
    if select.args.get("group") is not None:
        return keys
    for alias, relation_keys in _relation_keys(select, scope, table_keys).items():
        for key in relation_keys:
            mapped: set[str] = set()
            for column in key:
                name = next(
                    (p.alias_or_name for p in select.selects if _is_column(p, column, alias)),
                    None,
                )
                if name is None:
                    break
                mapped.add(name)
            else:
                keys.add(frozenset(mapped))
    return keys


def derive_keys(qualified: exp.Query, table_keys: TableKeys) -> Keys:
    root = build_scope(qualified)
    return _scope_keys(root, table_keys) if root is not None else set()


def proves_grain(keys: Keys, grain: list[str]) -> bool:
    """A unique subset of the grain makes the grain unique too."""
    wanted = set(grain)
    return any(key and key <= wanted for key in keys)
