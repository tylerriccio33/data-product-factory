"""Authoring and configuration schemas. Unknown keys are rejected so typos fail loudly."""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator

from dpf.findings import Severity

_DURATION = re.compile(r"^(\d+)(s|m|h|d)$")
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}
_IDENTIFIER = r"^[a-z][a-z0-9_]*$"
_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def parse_duration(value: Any) -> timedelta:
    if isinstance(value, timedelta):
        return value
    match = _DURATION.match(str(value))
    if not match:
        raise ValueError(f"invalid duration {value!r}: use a form like 30s, 15m, 6h, or 7d")
    return timedelta(**{_UNITS[match[2]]: int(match[1])})


Duration = Annotated[timedelta, BeforeValidator(parse_duration)]


def format_duration(value: timedelta) -> str:
    """A readable duration for messages: `1d 6h`, `90m`... never `1 day, 6:00:00`."""
    total = int(value.total_seconds())
    if total == 0:
        return "0s"
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        count, total = divmod(total, size)
        if count:
            parts.append(f"{count}{unit}")
    return " ".join(parts)


def parse_semver(version: str) -> tuple[int, int, int]:
    match = _SEMVER.match(version)
    if not match:
        raise ValueError(f"invalid version {version!r}: expected MAJOR.MINOR.PATCH")
    return int(match[1]), int(match[2]), int(match[3])


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- Source catalogs -----------------------------------------------------------------------


class SourceColumn(Strict):
    name: str
    type: str
    nullable: bool = True
    description: str = ""
    tags: list[str] = Field(default_factory=list)


class StreamConfig(Strict):
    event_time: str
    allowed_lateness: Duration = timedelta(0)


class SourceTable(Strict):
    name: str
    kind: Literal["batch", "stream"] = "batch"
    modeled: bool = True
    description: str = ""
    # The real three-part Trino name, e.g. lake.core.customers
    physical: str
    primary_key: list[str] = Field(default_factory=list)
    freshness_sla: Duration | None = None
    stream: StreamConfig | None = None
    columns: list[SourceColumn] = Field(default_factory=list)

    def column(self, name: str) -> SourceColumn | None:
        return next((c for c in self.columns if c.name == name), None)


class SourceCatalog(Strict):
    name: str
    tables: dict[str, SourceTable]


# --- Data products -------------------------------------------------------------------------


class Consumes(Strict):
    sources: list[str] = Field(default_factory=list)
    products: list[str] = Field(default_factory=list)


class UseCase(Strict):
    name: str
    consumer: str
    description: str


class ProductSpec(Strict):
    name: Annotated[str, Field(pattern=_IDENTIFIER)]
    version: str
    owner: str
    domain: str
    description: str
    tags: list[str] = Field(default_factory=list)
    use_cases: list[UseCase] = Field(default_factory=list)
    consumes: Consumes = Field(default_factory=Consumes)

    @field_validator("version")
    @classmethod
    def _valid_version(cls, value: str) -> str:
        parse_semver(value)
        return value


class RangeCheck(Strict):
    min: float | None = None
    max: float | None = None


class ColumnChecks(Strict):
    accepted_values: list[str] | None = None
    range: RangeCheck | None = None
    # A logical column reference, e.g. source.shop.customers.customer_id
    references: str | None = None


class ContractColumn(Strict):
    name: str
    type: str
    description: str = ""
    nullable: bool = True
    classification: Literal["public", "internal", "confidential", "pii", "restricted"] = "internal"
    checks: ColumnChecks = Field(default_factory=ColumnChecks)


class CustomCheck(Strict):
    name: str
    description: str
    # SELECT returning violating rows. Bare table names resolve to this product's outputs.
    sql: str
    severity: Severity = Severity.ERROR


class TableProperties(Strict):
    """Iceberg physical layout, rendered into the generated DDL."""

    # Iceberg partition transforms, e.g. ["month(opened_at)", "bucket(customer_id, 16)"]
    partitioning: list[str] = Field(default_factory=list)
    sorted_by: list[str] = Field(default_factory=list)
    format: Literal["PARQUET", "ORC", "AVRO"] = "PARQUET"


class ContractOutput(Strict):
    description: str = ""
    grain: list[str]
    table: TableProperties = Field(default_factory=TableProperties)
    columns: list[ContractColumn]
    min_rows: int = 1
    checks: list[CustomCheck] = Field(default_factory=list)

    def column(self, name: str) -> ContractColumn | None:
        return next((c for c in self.columns if c.name == name), None)


class SlaSpec(Strict):
    # Oldest acceptable data, measured against the logical clock (as_of).
    freshness: Duration
    # How often the product is built. Feeds the static freshness budget.
    schedule: Duration


class Contract(Strict):
    outputs: dict[str, ContractOutput]
    sla: SlaSpec


class Waiver(Strict):
    rule: str
    reason: Annotated[str, Field(min_length=15)]
    owner: str
    expires: date
    # Optional substring of the finding's message, for narrowing the waiver.
    match: str | None = None


# --- Factory configuration -----------------------------------------------------------------


class CatalogConfig(BaseModel):
    model_config = ConfigDict(extra="allow")
    adapter: str = "yaml"


class EnvironmentConfig(Strict):
    # The Trino catalog that this environment's products are written to.
    catalog: str
    # Added to every generated schema name, e.g. "dev_" gives dev_prd_customer_intel.
    schema_prefix: str = ""
    # Redirects source catalogs per environment, e.g. {lake: lake_dev}.
    source_catalogs: dict[str, str] = Field(default_factory=dict)
    # Pinned logical clock, or "now" to use the cluster's clock when the bundle runs.
    as_of: str = "now"


class GateConfig(Strict):
    uses: str
    id: str | None = None
    with_: dict[str, Any] = Field(default_factory=dict, alias="with")
    severity: dict[str, Severity] = Field(default_factory=dict)
    needs: list[str] = Field(default_factory=list)
    # Only run on products matching all of these filters.
    products: list[str] | None = None
    tags: list[str] | None = None
    allow_failure: bool = False

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    @property
    def gate_id(self) -> str:
        return self.id or self.uses


class StageConfig(Strict):
    name: str
    gates: list[GateConfig]
    # Run the next stage even when this one fails.
    continue_on_failure: bool = False


class PipelineConfig(Strict):
    stages: list[StageConfig]
    # Pipeline profiles were removed. Accepted and ignored so existing factory.yaml files load.
    profiles: dict[str, list[str]] = Field(default_factory=dict, exclude=True)


class PluginConfig(Strict):
    # A python file relative to the project, or an importable module.
    path: str | None = None
    module: str | None = None
    # Explicitly allow this plugin to replace existing registrations.
    override: bool = False
    options: dict[str, Any] = Field(default_factory=dict)


class FactoryConfig(Strict):
    name: str
    products_dir: str = "products"
    # Source-table test data for the local runtime: <fixtures_dir>/<catalog>/<table>.csv
    fixtures_dir: str = "fixtures"
    catalogs: dict[str, CatalogConfig] = Field(default_factory=dict)
    environments: dict[str, EnvironmentConfig]
    verify_environment: str = "ci"
    plugins: list[PluginConfig] = Field(default_factory=list)
    # When false, installed "dpf.plugins" entry points are ignored.
    entry_points: bool = True
    # Artifact generators to run for every product, on top of the core SQL bundle.
    artifacts: list[str] = Field(
        default_factory=lambda: ["catalog", "docs", "monitors", "pii_lineage"]
    )
    pipeline: PipelineConfig | None = None
