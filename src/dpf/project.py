"""Loads a factory project from disk and answers structural questions about it.

Malformed products never raise: they become findings, so one run can report every problem.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError

from dpf.errors import ConfigError
from dpf.findings import Finding, Severity
from dpf.hashing import digest, hash_file
from dpf.models import (
    Contract,
    FactoryConfig,
    ProductSpec,
    SourceCatalog,
    SourceTable,
    Waiver,
    parse_semver,
)
from dpf.plugins.registry import Registry, load_registry

REVIEWS_DIR = "reviews"
WAIVERS_FILE = "waivers.yaml"


@dataclass(frozen=True)
class ModelFile:
    name: str
    path: str
    sql: str


@dataclass
class Product:
    name: str
    root: Path
    rel_dir: str
    spec: ProductSpec
    contract: Contract
    models: dict[str, ModelFile]
    readme: str | None
    waivers: list[Waiver] = field(default_factory=list)

    @property
    def directory(self) -> Path:
        return self.root / self.rel_dir

    def source_files(self) -> list[Path]:
        """Files that define the product. Reviews and waivers sit on top and are excluded."""
        excluded = {REVIEWS_DIR}
        return sorted(
            path
            for path in self.directory.rglob("*")
            if path.is_file()
            and path.name != WAIVERS_FILE
            and not excluded.intersection(path.relative_to(self.directory).parts)
        )


def _load_yaml(path: Path) -> Any:
    return yaml.safe_load(path.read_text())


def _pydantic_findings(exc: ValidationError, file: str) -> list[Finding]:
    return [
        Finding(
            rule="LOAD002",
            severity=Severity.ERROR,
            message=f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}",
            file=file,
            hint="Fix the field to match the schema. Unknown keys are rejected on purpose.",
        )
        for err in exc.errors()
    ]


def _parse[T: BaseModel](
    model: type[T], path: Path, root: Path, findings: list[Finding], **extra: Any
) -> T | None:
    rel = path.relative_to(root).as_posix()
    if not path.is_file():
        findings.append(
            Finding(
                rule="LOAD001",
                severity=Severity.ERROR,
                message=f"Required file is missing: {rel}",
                file=rel,
                hint="Run `dpf new product <name>` to see the expected layout.",
            )
        )
        return None
    try:
        document = _load_yaml(path) or {}
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        findings.append(
            Finding(
                rule="LOAD003",
                severity=Severity.ERROR,
                message=f"Invalid YAML: {getattr(exc, 'problem', exc)}",
                file=rel,
                line=mark.line + 1 if mark else None,
            )
        )
        return None
    try:
        return model.model_validate({**extra, **document})
    except ValidationError as exc:
        findings.extend(_pydantic_findings(exc, rel))
        return None


def _load_product(directory: Path, root: Path, findings: list[Finding]) -> Product | None:
    rel_dir = directory.relative_to(root).as_posix()
    spec = _parse(ProductSpec, directory / "product.yaml", root, findings)
    contract = _parse(Contract, directory / "contract.yaml", root, findings)

    waivers: list[Waiver] = []
    waiver_path = directory / WAIVERS_FILE
    if waiver_path.is_file():
        for index, raw in enumerate(_load_yaml(waiver_path) or []):
            try:
                waivers.append(Waiver.model_validate(raw))
            except ValidationError as exc:
                rel = waiver_path.relative_to(root).as_posix()
                findings.extend(_pydantic_findings(exc, f"{rel}#{index}"))

    if spec is None or contract is None:
        return None
    if spec.name != directory.name:
        findings.append(
            Finding(
                rule="LOAD004",
                severity=Severity.ERROR,
                message=f"product.yaml names {spec.name!r} but the directory is {directory.name!r}",
                file=f"{rel_dir}/product.yaml",
            )
        )
        return None

    models = {
        path.stem: ModelFile(path.stem, path.relative_to(root).as_posix(), path.read_text())
        for path in sorted((directory / "models").glob("*.sql"))
    }
    readme_path = directory / "docs" / "README.md"
    return Product(
        name=spec.name,
        root=root,
        rel_dir=rel_dir,
        spec=spec,
        contract=contract,
        models=models,
        readme=readme_path.read_text() if readme_path.is_file() else None,
        waivers=waivers,
    )


class Project:
    def __init__(
        self,
        root: Path,
        config: FactoryConfig,
        registry: Registry,
        catalogs: dict[str, SourceCatalog],
        products: dict[str, Product],
        load_findings: list[Finding],
    ) -> None:
        self.root = root
        self.config = config
        self.registry = registry
        self.catalogs = catalogs
        self.products = products
        self.load_findings = load_findings

    # --- Dependency structure --------------------------------------------------------------

    def upstream(self, name: str) -> list[str]:
        product = self.products.get(name)
        if not product:
            return []
        return [d.product for d in product.spec.consumes.products if d.product in self.products]

    @cached_property
    def _order_and_cycles(self) -> tuple[list[str], list[str]]:
        order: list[str] = []
        state: dict[str, int] = {}
        cycles: list[str] = []

        def visit(name: str, trail: list[str]) -> None:
            if state.get(name) == 2:
                return
            if state.get(name) == 1:
                cycles.append(" -> ".join([*trail[trail.index(name) :], name]))
                return
            state[name] = 1
            for dep in sorted(self.upstream(name)):
                visit(dep, [*trail, name])
            state[name] = 2
            order.append(name)

        for name in sorted(self.products):
            visit(name, [])
        return order, cycles

    @property
    def topo_order(self) -> list[str]:
        return self._order_and_cycles[0]

    @property
    def cycles(self) -> list[str]:
        return self._order_and_cycles[1]

    def closure(self, name: str) -> list[str]:
        """Upstream products of name, in build order, excluding name itself."""
        seen: set[str] = set()

        def walk(current: str) -> None:
            for dep in self.upstream(current):
                if dep not in seen:
                    seen.add(dep)
                    walk(dep)

        walk(name)
        return [p for p in self.topo_order if p in seen]

    def consumers(self, name: str) -> list[str]:
        return [p for p in self.topo_order if name in self.upstream(p)]

    def source_table(self, ref: str) -> SourceTable | None:
        """Resolve a catalog.table reference."""
        catalog, _, table = ref.partition(".")
        found = self.catalogs.get(catalog)
        return found.tables.get(table) if found else None

    def closure_sources(self, name: str) -> list[str]:
        refs = {
            source
            for product in [*self.closure(name), name]
            for source in self.products[product].spec.consumes.sources
        }
        return sorted(refs)

    # --- Content identity ------------------------------------------------------------------

    def product_hash(self, name: str) -> str:
        product = self.products[name]
        return digest(
            {
                path.relative_to(product.directory).as_posix(): hash_file(path)
                for path in product.source_files()
            }
        )

    def closure_hash(self, name: str) -> str:
        """Identity of everything that can change this product's generated output."""
        sources = {
            ref: table.model_dump(mode="json")
            for ref in self.closure_sources(name)
            if (table := self.source_table(ref))
        }
        return digest(
            {
                "products": {p: self.product_hash(p) for p in [*self.closure(name), name]},
                "sources": sources,
            }
        )

    def project_hash(self) -> str:
        """Identity of every product, for gates that look across the whole dependency graph."""
        return digest({name: self.closure_hash(name) for name in sorted(self.products)})

    # --- Releases --------------------------------------------------------------------------

    @property
    def releases_dir(self) -> Path:
        return self.root / self.config.releases_dir

    def release_versions(self, name: str) -> list[str]:
        directory = self.releases_dir / name
        if not directory.is_dir():
            return []
        versions = [p.name for p in directory.iterdir() if (p / "manifest.json").is_file()]
        return sorted(versions, key=parse_semver)

    def release_manifest(self, name: str, version: str) -> dict[str, Any] | None:
        path = self.releases_dir / name / version / "manifest.json"
        return json.loads(path.read_text()) if path.is_file() else None

    def baseline_version(self, name: str, version: str) -> str | None:
        """The newest release older than version. Same-version releases are not a baseline,
        so cutting a release cannot invalidate the evidence or reviews behind it."""
        current = parse_semver(version)
        older = [v for v in self.release_versions(name) if parse_semver(v) < current]
        return older[-1] if older else None

    def released_contract(self, name: str, version: str) -> Contract | None:
        path = self.releases_dir / name / version / "contract.yaml"
        return Contract.model_validate(_load_yaml(path)) if path.is_file() else None

    # --- State locations -------------------------------------------------------------------

    @property
    def state_dir(self) -> Path:
        return self.root / ".dpf"

    def target_dir(self, env: str) -> Path:
        return self.root / "target" / env


def find_root(start: Path) -> Path:
    for candidate in [start, *start.parents]:
        if (candidate / "factory.yaml").is_file():
            return candidate
    raise ConfigError(f"No factory.yaml found in {start} or any parent directory")


def load_project(start: Path | None = None) -> Project:
    root = find_root((start or Path.cwd()).resolve())
    try:
        config = FactoryConfig.model_validate(_load_yaml(root / "factory.yaml") or {})
    except (ValidationError, yaml.YAMLError) as exc:
        raise ConfigError(f"factory.yaml is invalid: {exc}") from exc

    registry = load_registry(config, root)

    catalogs: dict[str, SourceCatalog] = {}
    for name, catalog_config in config.catalogs.items():
        options = catalog_config.model_dump(exclude={"adapter"})
        catalogs[name] = registry.catalog_adapter(catalog_config.adapter)(name, options, root)

    findings: list[Finding] = []
    products: dict[str, Product] = {}
    products_dir = root / config.products_dir
    if products_dir.is_dir():
        for directory in sorted(p for p in products_dir.iterdir() if p.is_dir()):
            if directory.name.startswith((".", "_")):
                continue
            product = _load_product(directory, root, findings)
            if product:
                products[product.name] = product

    project = Project(root, config, registry, catalogs, products, findings)
    project.load_findings.extend(
        Finding(
            rule="LOAD005",
            severity=Severity.ERROR,
            message=f"Product dependency cycle: {cycle}",
            hint="Data products must form a DAG. Extract the shared logic into its own product.",
        )
        for cycle in project.cycles
    )
    return project
