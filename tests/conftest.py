from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from support import copy_demo, load

from dpf.project import Project


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A private copy of the banking demo, safe to tamper with."""
    return copy_demo(tmp_path / "banking")


@pytest.fixture
def project(root: Path) -> Project:
    return load(root)


@pytest.fixture
def chdir_root(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(root)
    return root


@pytest.fixture(autouse=True, scope="session")
def _memoized_sqlfluff() -> Iterator[None]:
    """sqlfluff is ~85% of a pipeline run, and nearly every test lints the same demo SQL.

    Test-only memo: the same config files, options, SQL and path give the same violations, so
    results are identical to an unmemoized run. The product code is untouched.
    """
    from dpf.plugins.builtin import fluff

    real_build, real_lint = fluff.build_config, fluff.lint_sql
    configs: dict[tuple, Any] = {}
    lints: dict[tuple, list[Any]] = {}

    def build_config(root: Path, options: fluff.FluffConfig) -> Any:
        files = tuple(p.read_text() for p in fluff._config_files(root, options))
        key = (files, options.model_dump_json())
        if key not in configs:
            configs[key] = real_build(root, options)
        return configs[key]

    def lint_sql(config: Any, sql: str, path: str) -> list[Any]:
        key = (id(config), sql, path)
        if key not in lints:
            lints[key] = real_lint(config, sql, path)
        return lints[key]

    patch = pytest.MonkeyPatch()
    patch.setattr(fluff, "build_config", build_config)
    patch.setattr(fluff, "lint_sql", lint_sql)
    yield
    patch.undo()
