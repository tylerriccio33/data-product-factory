"""The declarative catalog: one YAML file listing tables, their Trino names, and their schemas."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from dpf.errors import ConfigError
from dpf.models import SourceCatalog, SourceTable


def load_yaml_catalog(name: str, options: dict[str, Any], root: Path) -> SourceCatalog:
    path = root / str(options.get("path", f"catalogs/{name}.yaml"))
    if not path.is_file():
        raise ConfigError(f"Catalog {name!r}: file not found: {path}")
    document = yaml.safe_load(path.read_text()) or {}
    tables: dict[str, SourceTable] = {}
    for table_name, spec in (document.get("tables") or {}).items():
        where = f"Catalog {name!r} table {table_name!r}"
        try:
            table = SourceTable.model_validate({"name": table_name, **spec})
        except ValidationError as exc:
            raise ConfigError(f"{where}: {exc}") from exc
        if len(table.physical.split(".")) != 3:
            raise ConfigError(f"{where}: physical must be catalog.schema.table")
        if table.kind == "stream" and table.stream is None:
            raise ConfigError(f"{where}: streams need a stream block")
        if not table.columns:
            raise ConfigError(f"{where}: declare columns, even raw ones, as nothing is inferred")
        tables[table_name] = table
    return SourceCatalog(name=name, tables=tables)
