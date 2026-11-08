"""Static understanding of a product's SQL.

Models use engine-independent logical names, which are plain parseable SQL:

    source.<catalog>.<table>    a table from a source catalog
    product.<product>.<output>  a published output of another data product
    <model>                     a sibling model in the same product
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, build_scope

from dpf.findings import Finding, Severity
from dpf.project import ModelFile, Product, Project
from dpf.sql.grain import Keys, TableKeys, derive_keys
from dpf.sql.types import TableTypes, canonical_type, infer_output_types

DIALECT = "trino"
PLACEHOLDER_TYPE = "TEXT"


@dataclass(frozen=True)
class Ref:
    kind: str  # source | product | model | invalid
    namespace: str
    name: str
    line: int | None = None

    @property
    def logical(self) -> str:
        if self.kind == "model":
            return self.name
        return f"{self.kind}.{self.namespace}.{self.name}"

    @property
    def dependency(self) -> str:
        """The name under which this is declared in product.yaml `consumes`."""
        return f"{self.namespace}.{self.name}" if self.kind == "source" else self.namespace


@dataclass(frozen=True, order=True)
class ColumnRef:
    table: str
    column: str

    def __str__(self) -> str:
        return f"{self.table}.{self.column}"


@dataclass
class ModelAnalysis:
    model: ModelFile
    ast: exp.Query | None = None
    refs: list[Ref] = field(default_factory=list)
    qualified: exp.Query | None = None
    columns: list[str] = field(default_factory=list)
    # Output column -> direct upstream columns, stopping at the sibling model boundary.
    lineage: dict[str, set[ColumnRef]] = field(default_factory=dict)
    # Columns that only shape which rows exist or how they group, for every output column.
    row_influence: set[ColumnRef] = field(default_factory=set)
    # Output column -> canonical Trino type, or None when it can't be proven statically.
    types: dict[str, str | None] = field(default_factory=dict)
    # Column sets provably unique in this model's output.
    keys: set[frozenset[str]] = field(default_factory=set)

    @property
    def name(self) -> str:
        return self.model.name

    @property
    def path(self) -> str:
        return self.model.path

    @property
    def sql(self) -> str:
        return self.model.sql


@dataclass
class ProductAnalysis:
    product: Product
    models: dict[str, ModelAnalysis]
    order: list[str]
    findings: list[Finding]
    # Model -> column -> terminal source or product columns.
    lineage: dict[str, dict[str, set[ColumnRef]]]


def node_line(node: exp.Expr, default: int | None = None) -> int | None:
    """The source line of a node, from its own metadata or its first located descendant."""
    for candidate in node.walk():
        line = candidate.meta.get("line")
        if line:
            return int(line)
    return default


def cte_names(ast: exp.Expr) -> set[str]:
    return {cte.alias for cte in ast.find_all(exp.CTE)}


def is_table_function(table: exp.Table) -> bool:
    return not isinstance(table.this, exp.Identifier)


def classify_table(table: exp.Table, ctes: set[str]) -> Ref | None:
    """None means the table is a CTE or table function rather than a dependency."""
    if is_table_function(table):
        return None
    line = node_line(table)
    parts = [p for p in (table.catalog, table.db, table.name) if p]
    if len(parts) == 1:
        if parts[0] in ctes:
            return None
        return Ref("model", "", parts[0], line)
    if len(parts) == 3 and parts[0] in {"source", "product"}:
        return Ref(parts[0], parts[1], parts[2], line)
    return Ref("invalid", "", ".".join(parts), line)


def table_refs(ast: exp.Expr) -> list[Ref]:
    ctes = cte_names(ast)
    refs = (classify_table(t, ctes) for t in ast.find_all(exp.Table))
    return [r for r in refs if r is not None]


def rewrite_tables(
    ast: exp.Expr, mapper: Callable[[Ref], tuple[str | None, str, str] | None]
) -> exp.Expr:
    """Copy the AST with logical table names swapped for (catalog, schema, table) names."""
    out = ast.copy()
    ctes = cte_names(out)
    for table in list(out.find_all(exp.Table)):
        ref = classify_table(table, ctes)
        if ref is None:
            continue
        mapped = mapper(ref)
        if mapped is None:
            continue
        catalog, schema, name = mapped
        table.set("catalog", exp.to_identifier(catalog) if catalog else None)
        table.set("db", exp.to_identifier(schema))
        table.set("this", exp.to_identifier(name))
    return out


def internal_form(ast: exp.Expr, product: str, models: set[str]) -> exp.Expr:
    """Give sibling references a three-part name so they share one schema with the others."""

    def mapper(ref: Ref) -> tuple[str | None, str, str] | None:
        if ref.kind == "model" and ref.name in models:
            return "model", product, ref.name
        return None

    return rewrite_tables(ast, mapper)


def _fqn(table: exp.Table) -> str:
    return ".".join(p for p in (table.catalog, table.db, table.name) if p)


def _output_names(scope: Scope) -> list[str]:
    expression = scope.expression
    return list(expression.named_selects) if isinstance(expression, exp.Query) else []


def _projection_sources(scope: Scope, indexes: list[int] | None) -> set[ColumnRef]:
    """Columns feeding output position(s) of a scope. Set operations match by position, since a
    UNION takes its names from the first branch only. None means the whole scope: a table
    function such as UNNEST has no projections to pick from."""
    expression = scope.expression
    if isinstance(expression, exp.SetOperation):
        return {
            ref
            for branch in scope.set_operation_scopes
            for ref in _projection_sources(branch, indexes)
        }
    if isinstance(expression, exp.Select) and indexes is not None:
        found: set[ColumnRef] = set()
        selects = expression.selects
        for index in indexes:
            if index < len(selects):
                found |= _expression_sources(scope, selects[index])
        return found
    return _expression_sources(scope, expression)


def _expression_sources(scope: Scope, expression: exp.Expr) -> set[ColumnRef]:
    found: set[ColumnRef] = set()
    for column in expression.find_all(exp.Column):
        source = scope.sources.get(column.table)
        if source is None:
            for inner in scope.subquery_scopes:
                candidate = inner.sources.get(column.table)
                if candidate is not None:
                    source = candidate
                    break
        if isinstance(source, exp.Table):
            found.add(ColumnRef(_fqn(source), column.name))
        elif isinstance(source, Scope):
            names = _output_names(source)
            indexes = [i for i, n in enumerate(names) if n == column.name]
            found |= _projection_sources(source, indexes if names else None)
    return found


def column_lineage(qualified: exp.Query) -> dict[str, set[ColumnRef]]:
    root = build_scope(qualified)
    if root is None:
        return {}
    result: dict[str, set[ColumnRef]] = {}
    for index, name in enumerate(qualified.named_selects):
        result.setdefault(name, set()).update(_projection_sources(root, [index]))
    return result


def _row_refs(scope: Scope, seen: set[int]) -> set[ColumnRef]:
    if id(scope) in seen:
        return set()
    seen.add(id(scope))
    found: set[ColumnRef] = set()
    expression = scope.expression
    if isinstance(expression, exp.Select):
        nodes: list[exp.Expr | None] = [
            expression.args.get(key) for key in ("where", "group", "having", "qualify", "order")
        ]
        for join in expression.args.get("joins") or []:
            nodes.append(join.args.get("on"))
        for node in nodes:
            if node is not None:
                found |= _expression_sources(scope, node)
    children = [s for s in scope.sources.values() if isinstance(s, Scope)]
    for child in [*children, *scope.set_operation_scopes]:
        found |= _row_refs(child, seen)
    return found


def row_lineage(qualified: exp.Query) -> set[ColumnRef]:
    """Columns that decide which rows exist or how they group (WHERE, JOIN ON, GROUP BY, HAVING,
    QUALIFY, ORDER BY) without feeding any output column's value. They shape every output column
    of the model, so this is one set per model."""
    root = build_scope(qualified)
    return _row_refs(root, set()) if root is not None else set()


def schema_for(project: Project, product: Product, include_self: bool = False) -> dict[str, Any]:
    source_schema = {
        catalog.name: {
            table.name: {c.name: PLACEHOLDER_TYPE for c in table.columns}
            for table in catalog.tables.values()
        }
        for catalog in project.catalogs.values()
    }
    product_schema = {
        other.name: {
            output: {c.name: PLACEHOLDER_TYPE for c in spec.columns}
            for output, spec in other.contract.outputs.items()
        }
        for other in project.products.values()
        if include_self or other.name != product.name
    }
    return {
        "source": source_schema,
        "product": product_schema,
        "model": {product.name: {}},
    }


def _table_types(
    project: Project, models: dict[str, ModelAnalysis], fqn: str
) -> dict[str, str | None]:
    parts = fqn.split(".")
    if len(parts) != 3:
        return {}
    kind, namespace, name = parts
    if kind == "source":
        table = project.source_table(f"{namespace}.{name}")
        return {c.name: canonical_type(c.type) for c in table.columns} if table else {}
    if kind == "product":
        upstream = project.products.get(namespace)
        output = upstream.contract.outputs.get(name) if upstream else None
        return {c.name: canonical_type(c.type) for c in output.columns} if output else {}
    if kind == "model" and name in models:
        return models[name].types
    return {}


def _table_keys(project: Project, models: dict[str, ModelAnalysis], fqn: str) -> Keys:
    parts = fqn.split(".")
    if len(parts) != 3:
        return set()
    kind, namespace, name = parts
    if kind == "source":
        table = project.source_table(f"{namespace}.{name}")
        return {frozenset(table.primary_key)} if table and table.primary_key else set()
    if kind == "product":
        upstream = project.products.get(namespace)
        output = upstream.contract.outputs.get(name) if upstream else None
        return {frozenset(output.grain)} if output else set()
    if kind == "model" and name in models:
        return models[name].keys
    return set()


def table_keys_for(project: Project, models: dict[str, ModelAnalysis]) -> TableKeys:
    return lambda fqn: _table_keys(project, models, fqn)


def table_types_for(project: Project, models: dict[str, ModelAnalysis]) -> TableTypes:
    return lambda fqn: _table_types(project, models, fqn)


def _model_order(models: dict[str, ModelAnalysis]) -> tuple[list[str], list[str]]:
    order: list[str] = []
    state: dict[str, int] = {}
    cycles: list[str] = []

    def visit(name: str, trail: list[str]) -> None:
        if state.get(name) == 2:
            return
        if state.get(name) == 1:
            cycles.append(" -> ".join([*trail, name]))
            return
        state[name] = 1
        for ref in models[name].refs:
            if ref.kind == "model" and ref.name in models:
                visit(ref.name, [*trail, name])
        state[name] = 2
        order.append(name)

    for name in sorted(models):
        visit(name, [])
    return order, cycles


def _unresolved_column_finding(message: str, model: ModelFile) -> Finding:
    match = re.search(r"Column '([^']+)'|Unknown column: (\S+)", message)
    line = None
    if match:
        needle = (match[1] or match[2]).rsplit(".", 1)[-1]
        for number, text in enumerate(model.sql.splitlines(), start=1):
            if re.search(rf"\b{re.escape(needle)}\b", text):
                line = number
                break
    return Finding(
        rule="SQL010",
        severity=Severity.ERROR,
        message=f"{message.split('. Line:')[0]} (in model {model.name})",
        file=model.path,
        line=line,
        hint="Check the column against the source catalog or the upstream product's contract.",
    )


def _non_empty(node: Any) -> Any:
    """sqlglot rejects a schema with a table that has no columns, e.g. a project with no
    catalogs yet, so leave empty namespaces out."""
    if not isinstance(node, dict):
        return node
    pruned = {key: _non_empty(value) for key, value in node.items()}
    return {key: value for key, value in pruned.items() if value != {}}


def _unanalyzable(name: str, model: ModelFile, reason: str) -> Finding:
    return Finding(
        rule="SQL011",
        severity=Severity.ERROR,
        message=f"Could not statically analyze model {name}: {reason}",
        file=model.path,
        hint="Simplify the query, or split it into smaller models.",
    )


def _qualify_failure(message: str, model: ModelFile) -> Finding:
    if "could not be resolved" in message or "Unknown column" in message:
        return _unresolved_column_finding(message, model)
    return _unanalyzable(model.name, model, message.split(". Line:")[0])


class NotOneStatement(ParseError):
    """The text parsed, but it is not exactly one statement."""


def parse_query(sql: str) -> exp.Expr:
    statements = [s for s in sqlglot.parse(sql, dialect=DIALECT) if s is not None]
    if len(statements) != 1:
        raise NotOneStatement(f"expected exactly one statement, found {len(statements)}")
    return statements[0]


def analyze_product(project: Project, product: Product) -> ProductAnalysis:
    findings: list[Finding] = []
    models: dict[str, ModelAnalysis] = {}

    for model in product.models.values():
        analysis = ModelAnalysis(model)
        models[model.name] = analysis
        try:
            ast = parse_query(model.sql)
        except NotOneStatement as exc:
            findings.append(
                Finding(
                    rule="SQL002",
                    severity=Severity.ERROR,
                    message=f"Model {model.name} must be a single SELECT query: {exc}",
                    file=model.path,
                    hint="The factory generates all DDL and DML from the contract.",
                )
            )
            continue
        except ParseError as exc:
            errors = exc.errors[0] if getattr(exc, "errors", None) else {}
            findings.append(
                Finding(
                    rule="SQL001",
                    severity=Severity.ERROR,
                    message=f"Cannot parse model {model.name}: {str(exc).splitlines()[0]}",
                    file=model.path,
                    line=errors.get("line"),
                    column=errors.get("col"),
                )
            )
            continue
        if not isinstance(ast, exp.Query):
            findings.append(
                Finding(
                    rule="SQL002",
                    severity=Severity.ERROR,
                    message=(
                        f"Model {model.name} must be a single SELECT query, "
                        f"found {type(ast).__name__.upper()}"
                    ),
                    file=model.path,
                    line=node_line(ast),
                    hint="The factory generates all DDL and DML from the contract.",
                )
            )
            continue
        analysis.ast = ast
        analysis.refs = table_refs(ast)

    order, cycles = _model_order(models)
    findings.extend(
        Finding(
            rule="SQL003",
            severity=Severity.ERROR,
            message=f"Model dependency cycle: {cycle}",
            file=f"{product.rel_dir}/models",
        )
        for cycle in cycles
    )

    schema = schema_for(project, product)
    names = set(models)

    def type_lookup(fqn: str) -> dict[str, str | None]:
        return _table_types(project, models, fqn)

    def key_lookup(fqn: str) -> Keys:
        return _table_keys(project, models, fqn)

    for name in order:
        analysis = models[name]
        if analysis.ast is None:
            continue
        internal = internal_form(analysis.ast, product.name, names)
        try:
            qualified = qualify(
                internal,
                schema=_non_empty(schema),
                dialect=DIALECT,
                validate_qualify_columns=True,
                quote_identifiers=False,
            )
        except OptimizeError as exc:
            # Never swallowed: a model that cannot be qualified is a finding, so that the
            # semantic rules going quiet on it can't read as a pass.
            findings.append(_qualify_failure(str(exc), analysis.model))
            continue
        except Exception as exc:  # sqlglot raises bare errors on some malformed inputs
            findings.append(_unanalyzable(name, analysis.model, str(exc)))
            continue
        if not isinstance(qualified, exp.Query):
            findings.append(_unanalyzable(name, analysis.model, "it is not a query"))
            continue
        analysis.qualified = qualified
        analysis.columns = list(qualified.named_selects)
        analysis.lineage = column_lineage(qualified)
        analysis.row_influence = row_lineage(qualified)
        schema["model"][product.name][name] = dict.fromkeys(analysis.columns, PLACEHOLDER_TYPE)
        analysis.types = infer_output_types(qualified, type_lookup)
        analysis.keys = derive_keys(qualified, key_lookup)

    return ProductAnalysis(
        product=product,
        models=models,
        order=[n for n in order if models[n].ast is not None],
        findings=findings,
        lineage=_terminal_lineage(product, models, order),
    )


def _terminal_lineage(
    product: Product, models: dict[str, ModelAnalysis], order: list[str]
) -> dict[str, dict[str, set[ColumnRef]]]:
    """Trace each model's columns through sibling models down to sources and other products."""
    prefix = f"model.{product.name}."
    resolved: dict[str, dict[str, set[ColumnRef]]] = {}
    for name in order:
        analysis = models[name]
        resolved[name] = {}
        for column, refs in analysis.lineage.items():
            terminal: set[ColumnRef] = set()
            for ref in refs:
                if ref.table.startswith(prefix):
                    sibling = ref.table.removeprefix(prefix)
                    terminal |= resolved.get(sibling, {}).get(ref.column, set())
                else:
                    terminal.add(ref)
            resolved[name][column] = terminal
    return resolved


class ProjectAnalysis:
    """Memoizes per-product analysis, since every static gate needs the same parsed SQL."""

    def __init__(self, project: Project) -> None:
        self.project = project
        self._products: dict[str, ProductAnalysis] = {}

    def of(self, name: str) -> ProductAnalysis:
        if name not in self._products:
            self._products[name] = analyze_product(self.project, self.project.products[name])
        return self._products[name]
