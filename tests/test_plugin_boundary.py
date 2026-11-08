"""The plugin boundary, checked on the source: user plugins touch only `dpf.plugins`."""

from __future__ import annotations

from pathlib import Path

import pytest

from dpf import scaffold
from dpf.plugins.registry import forbidden_imports

REPO = Path(__file__).resolve().parent.parent


def _example_plugins() -> list[Path]:
    return sorted(p for p in (REPO / "examples").rglob("*.py") if "__pycache__" not in p.parts)


@pytest.mark.parametrize("path", _example_plugins(), ids=lambda p: str(p.relative_to(REPO)))
def test_examples_import_only_dpf_plugins(path: Path) -> None:
    assert forbidden_imports(path.read_text()) == []


def test_the_scaffold_template_imports_only_dpf_plugins() -> None:
    source = scaffold.PLUGIN.format(name="x", upper="X")
    assert forbidden_imports(source) == []
    assert "from dpf.plugins import" in source


def test_every_public_name_resolves() -> None:
    import dpf.plugins

    for name in dpf.plugins.__all__:
        assert getattr(dpf.plugins, name) is not None, name
