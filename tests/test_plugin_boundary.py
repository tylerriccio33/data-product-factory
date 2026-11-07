"""The plugin boundary, checked on the source: plugins touch only `dpf.plugins`."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from dpf import scaffold
from dpf.plugins.registry import forbidden_imports

REPO = Path(__file__).resolve().parent.parent
PLUGIN_API = REPO / "src" / "dpf" / "plugins"
# Core modules the public API definitions may import at module level.
# `dpf.codegen` is imported inside GateContext.compiled(), at call time.
ALLOWED_CORE = {"dpf.findings", "dpf.errors", "dpf.plugins", "dpf.plugins.api", "dpf.plugins.views"}
ALLOWED_LAZY = {"dpf.codegen"}


def _example_plugins() -> list[Path]:
    return sorted(p for p in (REPO / "examples").rglob("*.py") if "__pycache__" not in p.parts)


@pytest.mark.parametrize("path", _example_plugins(), ids=lambda p: str(p.relative_to(REPO)))
def test_examples_import_only_dpf_plugins(path: Path) -> None:
    assert forbidden_imports(path.read_text()) == []


def test_the_scaffold_template_imports_only_dpf_plugins() -> None:
    source = scaffold.PLUGIN.format(name="x", upper="X")
    assert forbidden_imports(source) == []
    assert "from dpf.plugins import" in source


def _dpf_imports(path: Path) -> list[tuple[str, bool]]:
    """(module, lazy) for each dpf import. TYPE_CHECKING blocks are skipped; imports inside a
    function body are lazy."""
    tree = ast.parse(path.read_text())
    found: list[tuple[str, bool]] = []

    def walk(node: ast.AST, lazy: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.If) and "TYPE_CHECKING" in ast.unparse(child.test):
                continue
            inner = lazy or isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef)
            if isinstance(child, ast.ImportFrom) and child.level == 0 and child.module:
                if child.module == "dpf" or child.module.startswith("dpf."):
                    found.append((child.module, lazy))
            elif isinstance(child, ast.Import):
                found.extend((a.name, lazy) for a in child.names if a.name.startswith("dpf"))
            walk(child, inner)

    walk(tree, False)
    return found


@pytest.mark.parametrize("name", ["api.py", "views.py"])
def test_the_plugin_api_imports_core_only_under_type_checking_or_the_allowlist(name: str) -> None:
    for module, lazy in _dpf_imports(PLUGIN_API / name):
        allowed = ALLOWED_CORE | (ALLOWED_LAZY if lazy else set())
        assert module in allowed, f"{name} imports {module} outside the allowlist"
