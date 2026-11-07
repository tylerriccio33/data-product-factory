"""Read-only views of a project: lineage, the product graph, source catalogs, rule docs.

These are plain functions that return data. They have no command of their own; the `done`
command exposes them.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from dpf.contracts import Bump, actual_bump, diff_contracts
from dpf.errors import FactoryError
from dpf.models import Contract, parse_semver
from dpf.project import Project
from dpf.sql.analysis import ProjectAnalysis


def lineage_document(project: Project, product: str, column: str | None = None) -> dict[str, Any]:
    """Column-level lineage per output, down to source tables and upstream products."""
    if product not in project.products:
        raise FactoryError(f"Unknown product {product!r}")
    analysis = ProjectAnalysis(project).of(product)
    document = {
        output: {c: sorted(str(r) for r in refs) for c, refs in analysis.lineage[output].items()}
        for output in project.products[product].contract.outputs
        if output in analysis.lineage
    }
    if column:
        output_name, _, column_name = column.partition(".")
        document = {output_name: document.get(output_name, {})}
        if column_name:
            document[output_name] = {column_name: document[output_name].get(column_name, [])}
    return document


def pii_document(project: Project, product: str, column: str | None = None) -> dict[str, Any]:
    """Where tagged source columns went, optionally narrowed to `output[.column]`."""
    from dpf.pii import pii_report

    if product not in project.products:
        raise FactoryError(f"Unknown product {product!r}")
    report = pii_report(project, ProjectAnalysis(project), project.products[product])
    if column:
        output_name, _, column_name = column.partition(".")
        report["columns"] = [
            c
            for c in report["columns"]
            if c["output"] == output_name and (not column_name or c["column"] == column_name)
        ]
    return report


def graph_document(project: Project) -> list[dict[str, Any]]:
    """Products in build order, with their upstreams and consumers."""
    return [
        {
            "product": name,
            "version": project.products[name].spec.version,
            "upstream": project.upstream(name),
            "consumers": project.consumers(name),
            "sources": sorted(project.products[name].spec.consumes.sources),
        }
        for name in project.topo_order
    ]


def catalog_document(project: Project, ref: str | None = None) -> list[dict[str, Any]]:
    """Source tables, optionally narrowed to `catalog` or `catalog.table`."""
    catalog_name, _, table_name = (ref or "").partition(".")
    return [
        {"catalog": catalog.name, **table.model_dump(mode="json")}
        for catalog in project.catalogs.values()
        for table in catalog.tables.values()
        if (not catalog_name or catalog.name == catalog_name)
        and (not table_name or table.name == table_name)
    ]


def explain_rule(project: Project, rule: str) -> dict[str, str]:
    """A finding's rule: what it means and how to fix it."""
    key = rule.upper()
    if key.startswith("FLUFF.") and key not in project.registry.rule_docs:
        key = key if key in {"FLUFF.PRS", "FLUFF.TMP"} else "FLUFF.<code>"
    doc = project.registry.rule_docs.get(key)
    if doc is None:
        raise FactoryError(f"No documentation for rule {rule!r}")
    return {"id": doc.id, "summary": doc.summary, "explanation": doc.explanation, "fix": doc.fix}


# --- Contract diff against git ------------------------------------------------------------------


def _git(root: Path, *args: str) -> str | None:
    """stdout of a git command in `root`, or None when it fails. No git is a clear error."""
    try:
        done = subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True, check=False
        )
    except FileNotFoundError as exc:
        raise FactoryError("--diff needs git, which is not installed") from exc
    return done.stdout.strip() if done.returncode == 0 else None


def _default_base(root: Path) -> tuple[str, str]:
    """The merge-base of HEAD with the default branch, as (commit, description)."""
    candidates = []
    head = _git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if head:
        candidates.append(head)
    candidates += ["origin/main", "origin/master", "main", "master"]
    for candidate in candidates:
        if _git(root, "rev-parse", "--verify", "--quiet", candidate) is None:
            continue
        base = _git(root, "merge-base", "HEAD", candidate)
        if base:
            return base, f"merge-base with {candidate}"
    raise FactoryError(
        "No default branch found (tried origin/HEAD, origin/main, origin/master, main, master). "
        "Pass a ref: `dpf done PRODUCT --diff REF`."
    )


def _suggest(version: str, bump: Bump) -> str:
    major, minor, patch = parse_semver(version)
    return {
        Bump.MAJOR: f"{major + 1}.0.0",
        Bump.MINOR: f"{major}.{minor + 1}.0",
        Bump.PATCH: f"{major}.{minor}.{patch + 1}",
    }.get(bump, version)


def diff_document(project: Project, product: str, ref: str | None = None) -> dict[str, Any]:
    """The product's contract now against its contract at a git ref, with the bump it calls for.

    A suggestion only: nothing consumes it and nothing fails on it."""
    if product not in project.products:
        raise FactoryError(f"Unknown product {product!r}")
    current = project.products[product]
    top = _git(project.root, "rev-parse", "--show-toplevel")
    if top is None:
        raise FactoryError("--diff needs a git repository: this project is not in one")
    if ref is None:
        commit, base = _default_base(project.root)
    else:
        commit = _git(project.root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}") or ""
        if not commit:
            raise FactoryError(f"Unknown git ref {ref!r}")
        base = ref
    relative = current.directory.resolve().relative_to(Path(top).resolve()).as_posix()

    def at_ref(name: str) -> str | None:
        return _git(project.root, "show", f"{commit}:{relative}/{name}")

    document: dict[str, Any] = {
        "product": product,
        "ref": base,
        "commit": commit[:10],
        "new_version": current.spec.version,
    }
    old_contract, old_product = at_ref("contract.yaml"), at_ref("product.yaml")
    if old_contract is None or old_product is None:
        return {**document, "old_version": None, "changes": [], "required": "none", "new": True}
    try:
        old = Contract.model_validate(yaml.safe_load(old_contract))
        old_version = str(yaml.safe_load(old_product)["version"])
    except (ValidationError, yaml.YAMLError, KeyError, TypeError) as exc:
        raise FactoryError(f"The contract of {product} at {base} does not load: {exc}") from exc
    changes = diff_contracts(old, current.contract)
    required = max((c.bump for c in changes), default=Bump.NONE)
    declared = actual_bump(old_version, current.spec.version)
    return {
        **document,
        "old_version": old_version,
        "changes": [{"bump": c.bump.name.lower(), "message": c.message} for c in changes],
        "required": required.name.lower(),
        "declared": declared.name.lower(),
        "covered": declared >= required,
        "suggested_version": _suggest(old_version, required),
    }


def render_diff(document: dict[str, Any]) -> str:
    head = f"{document['product']}: contract changes since {document['ref']} ({document['commit']})"
    if document.get("new"):
        return f"{head}\n  The product did not exist at that ref, so there is nothing to compare."
    lines = [head]
    lines += [f"  [{c['bump']}] {c['message']}" for c in document["changes"]]
    if not document["changes"]:
        return f"{head}\n  No contract changes. No version bump is needed."
    old, new = document["old_version"], document["new_version"]
    lines.append("")
    if document["covered"]:
        lines.append(
            f"Suggested bump: {document['required']}. product.yaml says {new} (was {old}), "
            "which covers it."
        )
    else:
        lines.append(
            f"Suggested bump: {document['required']} ({old} -> {document['suggested_version']}). "
            f"product.yaml still says {new}. A suggestion only; nothing fails on it."
        )
    return "\n".join(lines)


# --- Plain text for the documents above ------------------------------------------------------


def render_lineage(document: dict[str, Any]) -> str:
    lines = []
    for output, columns in document.items():
        for column, sources in columns.items():
            lines.append(
                f"{output}.{column} <- {', '.join(sources) if sources else '(no columns)'}"
            )
    return "\n".join(lines) or "No lineage for that selection."


def render_pii(document: dict[str, Any]) -> str:
    summary = document["summary"]
    lines = [
        f"{document['product']}: {summary['columns']} sensitive column(s), "
        f"{summary['violation']} violation(s), {summary['waived']} waived, "
        f"{summary['indirect']} indirect"
    ]
    for column in document["columns"]:
        lines.append(
            f"  {column['output']}.{column['column']}  {column['classification']}  "
            f"[{column['status']}]"
        )
        for source in column["sources"]:
            lines.append(f"      <- {source['source']} ({source['tag']}, {source['influence']})")
        for entry in column["findings"]:
            lines.append(f"      {entry['rule']}: {entry['message']}")
    return "\n".join(lines)


def render_graph(document: list[dict[str, Any]]) -> str:
    lines = []
    for entry in document:
        lines.append(f"{entry['product']} {entry['version']}")
        for label, key in (
            ("sources", "sources"),
            ("upstream", "upstream"),
            ("consumers", "consumers"),
        ):
            if entry[key]:
                lines.append(f"    {label}: {', '.join(entry[key])}")
    return "\n".join(lines)


def render_catalog(document: list[dict[str, Any]]) -> str:
    lines = []
    for table in document:
        key = f", key {', '.join(table['primary_key'])}" if table["primary_key"] else ""
        lines.append(f"{table['catalog']}.{table['name']}  {table['physical']}{key}")
        lines.append(f"    {', '.join(c['name'] for c in table['columns'])}")
    return "\n".join(lines) or "No matching source tables."


def render_rule(document: dict[str, str]) -> str:
    lines = [f"{document['id']}  {document['summary']}"]
    if document["explanation"]:
        lines.append(f"  {document['explanation']}")
    if document["fix"]:
        lines.append(f"  fix: {document['fix']}")
    return "\n".join(lines)
