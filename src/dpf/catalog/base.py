"""The source catalog adapter seam: how the factory learns about the data it is given."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

from dpf.models import SourceCatalog


class CatalogAdapter(Protocol):
    """Turns adapter-specific configuration into the factory's catalog model."""

    def __call__(self, name: str, options: dict[str, Any], root: Path) -> SourceCatalog: ...
