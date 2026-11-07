"""Read-only views of everything the factory knows: the one data model a plugin sees.

A plugin is a peer of the core checks: it can read the whole project, every query as written, the
compiled plan, the sources and the contracts. It can change none of it. These types are frozen
dataclasses holding tuples and read-only mappings; anything mutable that you ask for (an AST, a
report) is a private copy, so editing it has no effect on the factory.

This module does not import the factory core. The factory-side construction is in
`dpf.plugins.bridge`.
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal

from sqlglot import exp

from dpf.errors import PluginError
from dpf.findings import Finding, GateResult, Severity

# --- Reading SQL as written: comments and grep ---------------------------------------------------

Region = Literal["code", "string", "comment"]


@dataclass(frozen=True)
class Comment:
    line: int  # 1-based, where the comment starts
    column: int  # 1-based
    text: str  # including the `--` or `/* */` markers
    kind: Literal["line", "block"]


@dataclass(frozen=True)
class GrepMatch:
    line: int
    column: int
    text: str  # the matched text
    line_text: str  # the whole line the match starts on
    region: Region  # where the match starts


def scan_sql(text: str) -> list[tuple[Region, int, int]]:
    """Split SQL text into code, string and comment spans, covering every character once.

    Understands `'strings'` and `"identifiers"` (a doubled quote is an escape), backtick
    identifiers, `-- line` and `/* block */` comments, so a `--` inside a string is not a comment.
    """
    spans: list[tuple[Region, int, int]] = []
    i = start = 0
    n = len(text)

    def flush(end: int) -> None:
        if end > start:
            spans.append(("code", start, end))

    while i < n:
        char = text[i]
        if char in "'\"`":
            flush(i)
            j = i + 1
            while j < n:
                if text[j] == char:
                    if j + 1 < n and text[j + 1] == char:
                        j += 2
                        continue
                    break
                j += 1
            j = min(j + 1, n)
            spans.append(("string" if char == "'" else "code", i, j))
            i = start = j
        elif text.startswith("--", i):
            flush(i)
            j = text.find("\n", i)
            j = n if j < 0 else j
            spans.append(("comment", i, j))
            i = start = j
        elif text.startswith("/*", i):
            flush(i)
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            spans.append(("comment", i, j))
            i = start = j
        else:
            i += 1
    flush(n)
    return spans


def _position(text: str, offset: int) -> tuple[int, int]:
    line = text.count("\n", 0, offset) + 1
    return line, offset - (text.rfind("\n", 0, offset) + 1) + 1


def comments_of(text: str) -> tuple[Comment, ...]:
    found = []
    for region, start, end in scan_sql(text):
        if region == "comment":
            line, column = _position(text, start)
            found.append(
                Comment(line, column, text[start:end], "line" if text[start] == "-" else "block")
            )
    return tuple(found)


def grep_text(text: str, pattern: str, flags: int = 0) -> tuple[GrepMatch, ...]:
    spans = scan_sql(text)
    starts = [s[1] for s in spans]
    matches = []
    for found in re.finditer(pattern, text, re.MULTILINE | flags):
        index = max(bisect.bisect_right(starts, found.start()) - 1, 0)
        region: Region = spans[index][0] if spans else "code"
        line, column = _position(text, found.start())
        matches.append(GrepMatch(line, column, found.group(0), text.split("\n")[line - 1], region))
    return tuple(matches)


# --- Contracts, specs, sources -------------------------------------------------------------------


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    type: str
    nullable: bool
    classification: str  # public | internal | confidential | pii | restricted
    description: str
    accepted_values: tuple[str, ...] | None
    min: float | None
    max: float | None
    references: str | None  # a logical column reference, e.g. source.shop.customers.customer_id


@dataclass(frozen=True)
class CustomCheckInfo:
    name: str
    description: str
    sql: str
    severity: Severity


@dataclass(frozen=True)
class OutputInfo:
    name: str
    description: str
    grain: tuple[str, ...]
    columns: tuple[ColumnInfo, ...]
    min_rows: int
    checks: tuple[CustomCheckInfo, ...]
    partitioning: tuple[str, ...]
    sorted_by: tuple[str, ...]
    format: str


@dataclass(frozen=True)
class SlaInfo:
    freshness: timedelta
    schedule: timedelta


@dataclass(frozen=True)
class UseCaseInfo:
    name: str
    consumer: str
    description: str


@dataclass(frozen=True)
class WaiverInfo:
    rule: str
    reason: str
    owner: str
    expires: date
    match: str | None


@dataclass(frozen=True)
class SourceColumnInfo:
    name: str
    type: str
    nullable: bool
    description: str
    tags: tuple[str, ...]


@dataclass(frozen=True)
class StreamInfo:
    event_time: str
    allowed_lateness: timedelta


@dataclass(frozen=True)
class SourceInfo:
    name: str  # catalog.table, as written in `consumes.sources`
    physical: str
    kind: str  # batch | stream
    modeled: bool
    description: str
    primary_key: tuple[str, ...]
    freshness_sla: timedelta | None
    stream: StreamInfo | None
    columns: tuple[SourceColumnInfo, ...]


@dataclass(frozen=True)
class CatalogInfo:
    name: str
    tables: Mapping[str, SourceInfo]


@dataclass(frozen=True)
class EnvironmentInfo:
    name: str
    catalog: str
    schema_prefix: str
    source_catalogs: Mapping[str, str]
    as_of: str
    require_release: bool


# --- Queries and the plan ------------------------------------------------------------------------


@dataclass(frozen=True)
class RefInfo:
    kind: str  # source | product | model | invalid
    namespace: str
    name: str
    line: int | None


@dataclass(frozen=True)
class ModelInfo:
    name: str
    path: str  # relative to the project root
    sql: str  # exactly as written, comments included
    refs: tuple[RefInfo, ...]
    columns: tuple[str, ...]  # output column names, when they can be derived
    types: Mapping[str, str | None]  # output column -> inferred Trino type, None if unprovable
    lineage: Mapping[str, tuple[str, ...]]  # output column -> direct upstream "table.column"
    row_influence: tuple[str, ...]  # columns that only shape which rows exist or how they group
    keys: tuple[tuple[str, ...], ...]  # column sets provably unique in the output
    _ast: exp.Query | None = field(repr=False)
    _rendered: Callable[[str | None], str | None] = field(repr=False)

    @property
    def ast(self) -> exp.Query | None:
        """A private copy of the parsed statement (None if it does not parse). Line numbers are
        in each node's `meta["line"]`; see `node_line`. Mutating it never reaches the factory."""
        return self._ast.copy() if self._ast is not None else None

    @property
    def lines(self) -> tuple[str, ...]:
        return tuple(self.sql.split("\n"))

    @property
    def comments(self) -> tuple[Comment, ...]:
        """Every comment, found by scanning the text: a `--` inside a string is not one."""
        return comments_of(self.sql)

    def grep(self, pattern: str, flags: int = 0) -> tuple[GrepMatch, ...]:
        """Regex search over the raw text, each match tagged code, string or comment."""
        return grep_text(self.sql, pattern, flags)

    def rendered_sql(self, env: str | None = None) -> str | None:
        """The physical SQL this model becomes in an environment (default: the verify one)."""
        return self._rendered(env)


@dataclass(frozen=True)
class PlanModel:
    name: str
    path: str
    published: bool  # an output of the product, versus an intermediate model
    rendered_sql: str


@dataclass(frozen=True)
class CheckInfo:
    id: str
    output: str
    kind: str
    severity: Severity
    description: str
    sql: str


@dataclass(frozen=True)
class PlanInfo:
    """The compiled plan of one product in one environment."""

    product: str
    env: str
    models: tuple[PlanModel, ...]  # in build order
    setup_statements: tuple[str, ...]
    build_statements: tuple[str, ...]
    publish_statements: tuple[str, ...]
    checks: tuple[CheckInfo, ...]
    core_files: Mapping[str, str]  # 01_setup.sql ... 04_publish.sql, before any artifact
    _names: Callable[[str, str], str] = field(repr=False)

    def published_name(self, table: str) -> str:
        """Fully qualified, quoted name of a table in the published schema."""
        return self._names("published", table)

    def staging_name(self, table: str) -> str:
        return self._names("staging", table)

    def intermediate_name(self, table: str) -> str:
        return self._names("intermediate", table)

    def source_name(self, source: str) -> str:
        """The environment's name for a source, from `catalog.table` as in `consumes.sources`."""
        return self._names("source", source)


@dataclass(frozen=True)
class GrainProof:
    output: str
    grain: tuple[str, ...]
    proven: bool  # False means no proof was found, not that the grain is wrong
    provable_keys: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class ProductInfo:
    name: str
    version: str
    owner: str
    domain: str
    description: str
    tags: tuple[str, ...]
    use_cases: tuple[UseCaseInfo, ...]
    rel_dir: str  # the product directory, relative to the project root
    readme: str | None
    waivers: tuple[WaiverInfo, ...]
    outputs: Mapping[str, OutputInfo]
    sla: SlaInfo
    models: Mapping[str, ModelInfo]  # in dependency order
    consumed_sources: tuple[str, ...]  # `catalog.table`, as declared
    consumed_products: Mapping[str, int]  # upstream product -> pinned major version
    # model -> column -> terminal source or product columns ("table.column")
    lineage: Mapping[str, Mapping[str, tuple[str, ...]]]
    _grain: Callable[[], tuple[GrainProof, ...]] = field(repr=False)
    _pii: Callable[[], dict[str, Any]] = field(repr=False)
    _plan: Callable[[str | None], PlanInfo] = field(repr=False)

    @property
    def grain_proofs(self) -> tuple[GrainProof, ...]:
        return self._grain()

    def pii_report(self) -> dict[str, Any]:
        """Where each sensitive source column went and how outputs are classified. A fresh copy."""
        return self._pii()

    def plan(self, env: str | None = None) -> PlanInfo:
        return self._plan(env)


@dataclass(frozen=True)
class ProjectInfo:
    root: Path
    products: Mapping[str, ProductInfo]  # built on first access
    topo_order: tuple[str, ...]  # upstream products first
    environments: Mapping[str, EnvironmentInfo]
    catalogs: Mapping[str, CatalogInfo]
    default_env: str
    _upstream: Callable[[str], tuple[str, ...]] = field(repr=False)

    def product(self, name: str) -> ProductInfo:
        try:
            return self.products[name]
        except KeyError:
            raise PluginError(
                f"Unknown product {name!r}. Known: {', '.join(self.products)}"
            ) from None

    def upstream(self, name: str) -> tuple[str, ...]:
        return self._upstream(name)

    def consumers(self, name: str) -> tuple[str, ...]:
        return tuple(p for p in self.topo_order if name in self.upstream(p))

    def closure(self, name: str) -> tuple[str, ...]:
        """Every product upstream of `name`, in build order."""
        seen: set[str] = set()
        stack = [name]
        while stack:
            for dep in self.upstream(stack.pop()):
                if dep not in seen:
                    seen.add(dep)
                    stack.append(dep)
        return tuple(p for p in self.topo_order if p in seen)

    def source(self, ref: str) -> SourceInfo | None:
        """Resolve `catalog.table`."""
        catalog, _, table = ref.partition(".")
        found = self.catalogs.get(catalog)
        return found.tables.get(table) if found else None

    def _resolve(self, relpath: str) -> Path:
        root = self.root.resolve()
        path = (root / relpath).resolve()
        if not path.is_relative_to(root):
            raise PluginError(f"Path {relpath!r} is outside the project root")
        return path

    def read_text(self, relpath: str) -> str:
        """Any file under the project root. A path that escapes the root is an error."""
        path = self._resolve(relpath)
        if not path.is_file():
            raise PluginError(f"No such file: {relpath!r}")
        return path.read_text()

    def list_files(self, pattern: str = "**/*") -> tuple[str, ...]:
        """Files under the project root matching a glob, as sorted posix paths relative to it.
        `.git`, `.dpf`, `.venv` and `__pycache__` are skipped."""
        root = self.root.resolve()
        skipped = {".git", ".dpf", ".venv", "__pycache__"}
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            raise PluginError(f"Pattern {pattern!r} is outside the project root")
        return tuple(
            sorted(
                p.relative_to(root).as_posix()
                for p in root.glob(pattern)
                if p.is_file() and not skipped.intersection(p.relative_to(root).parts)
            )
        )


# --- The contexts: one shape for gates, lint rules and artifact generators ------------------------


@dataclass(frozen=True, kw_only=True)
class _Context:
    project: ProjectInfo
    product: ProductInfo
    env: str

    def plan(self) -> PlanInfo:
        return self.product.plan(self.env)

    def read_text(self, relpath: str) -> str:
        return self.project.read_text(relpath)

    def list_files(self, pattern: str = "**/*") -> tuple[str, ...]:
        return self.project.list_files(pattern)


@dataclass(frozen=True, kw_only=True)
class GateContext(_Context):
    config: Any  # the gate's validated `Config`
    gate_id: str
    _bundle: Callable[[], Mapping[str, str]] = field(repr=False)

    def bundle(self) -> Mapping[str, str]:
        """The complete generated bundle for this product, artifacts included. Gates only: an
        artifact generator can't see the bundle it is part of."""
        return self._bundle()

    def finding(
        self,
        rule: str,
        message: str,
        severity: Severity = Severity.ERROR,
        file: str | None = None,
        line: int | None = None,
        hint: str | None = None,
    ) -> Finding:
        return Finding(
            rule=rule, severity=severity, message=message, file=file, line=line, hint=hint
        )


@dataclass(frozen=True, kw_only=True)
class LintContext(_Context):
    model: ModelInfo

    def finding(
        self,
        rule: str,
        message: str,
        severity: Severity = Severity.ERROR,
        node: exp.Expression | None = None,
        hint: str | None = None,
        line: int | None = None,
    ) -> Finding:
        """A finding located in this model's file, at `line`, else at `node`'s line."""
        return Finding(
            rule=rule,
            severity=severity,
            message=message,
            file=self.model.path,
            line=line or (node_line(node) if node is not None else None),
            hint=hint,
        )


@dataclass(frozen=True, kw_only=True)
class ArtifactContext(_Context):
    options: Mapping[str, Any]


def node_line(node: exp.Expression, default: int | None = None) -> int | None:
    """The source line of a node of `ModelInfo.ast`, from itself or its first located child."""
    for candidate in node.walk():
        line = candidate.meta.get("line")
        if line:
            return int(line)
    return default


@dataclass(frozen=True)
class RunSummary:
    """What a hook or reporter sees of a finished run."""

    profile: str
    exit_code: int
    results: tuple[GateResult, ...]
    load_findings: tuple[Finding, ...]
    next_actions: tuple[str, ...]
    # Problems with the run itself, such as a hook that raised (HOOK001). They never change
    # `exit_code`.
    warnings: tuple[Finding, ...]

    def for_product(self, product: str) -> list[GateResult]:
        return [r for r in self.results if r.product == product]
