from __future__ import annotations

from pathlib import Path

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
