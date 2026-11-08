"""Terminal colors in ruff's style, using click's styling and no extra dependency.

Color is on when stdout is a TTY, forced on by FORCE_COLOR (any value but "" or "0"), and
forced off by NO_COLOR (any non-empty value), which wins over FORCE_COLOR.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager

import click
import typer

from dpf.findings import Severity

_SEVERITY_COLOR = {Severity.ERROR: "red", Severity.WARNING: "yellow", Severity.INFO: "blue"}


_off = False


@contextmanager
def plain() -> Iterator[None]:
    """Build text without color, for files."""
    global _off
    saved, _off = _off, True
    try:
        yield
    finally:
        _off = saved


def enabled() -> bool:
    if _off:
        return False
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR", "0") not in {"", "0"}:
        return True
    return sys.stdout.isatty()


def paint(text: str, fg: str | None = None, *, bold: bool = False, dim: bool = False) -> str:
    return click.style(text, fg=fg, bold=bold, dim=dim) if enabled() else text


def bold(text: str) -> str:
    return paint(text, bold=True)


def dim(text: str) -> str:
    return paint(text, "cyan", dim=True)


def good(text: str) -> str:
    return paint(text, "green")


def bad(text: str) -> str:
    return paint(text, "red")


def warn(text: str) -> str:
    return paint(text, "yellow")


def rule(code: str, severity: Severity) -> str:
    return paint(code, _SEVERITY_COLOR[severity], bold=True)


def help_line(hint: str, indent: str = "  ") -> str:
    return f"{indent}{paint('help:', 'cyan', bold=True)} {paint(hint, 'green')}"


def echo(text: str = "", *, err: bool = False) -> None:
    """Print, keeping our ANSI codes when color is on (click would strip them off a pipe)."""
    typer.echo(text, err=err, color=True if enabled() else None)
