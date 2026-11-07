"""Semantic contract diffing: which changes break consumers, and which bump they require."""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

from dpf.models import Contract, parse_semver


class Bump(IntEnum):
    NONE = 0
    PATCH = 1
    MINOR = 2
    MAJOR = 3


@dataclass(frozen=True)
class ContractChange:
    bump: Bump
    message: str


# Safe widenings: every value of the old type fits in the new one.
_WIDENINGS: dict[str, set[str]] = {
    "TINYINT": {"SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "DOUBLE"},
    "SMALLINT": {"INTEGER", "BIGINT", "HUGEINT", "DOUBLE"},
    "INTEGER": {"BIGINT", "HUGEINT", "DOUBLE"},
    "BIGINT": {"HUGEINT"},
    "FLOAT": {"DOUBLE"},
    "DATE": {"TIMESTAMP"},
}


def diff_contracts(old: Contract, new: Contract) -> list[ContractChange]:
    changes: list[ContractChange] = []

    def add(bump: Bump, message: str) -> None:
        changes.append(ContractChange(bump, message))

    for name in sorted(set(old.outputs) - set(new.outputs)):
        add(Bump.MAJOR, f"output {name} was removed")
    for name in sorted(set(new.outputs) - set(old.outputs)):
        add(Bump.MINOR, f"output {name} was added")

    for name in sorted(set(old.outputs) & set(new.outputs)):
        before, after = old.outputs[name], new.outputs[name]
        if before.grain != after.grain:
            add(Bump.MAJOR, f"{name}: grain changed from {before.grain} to {after.grain}")
        if before.description != after.description:
            add(Bump.PATCH, f"{name}: description changed")
        if len(after.checks) > len(before.checks):
            add(Bump.MINOR, f"{name}: custom checks were added")
        if {c.name for c in before.checks} - {c.name for c in after.checks}:
            add(Bump.MAJOR, f"{name}: a custom check was removed, weakening a guarantee")
        old_columns = {c.name: c for c in before.columns}
        new_columns = {c.name: c for c in after.columns}
        for column in sorted(set(old_columns) - set(new_columns)):
            add(Bump.MAJOR, f"{name}.{column} was removed")
        for column in sorted(set(new_columns) - set(old_columns)):
            add(Bump.MINOR, f"{name}.{column} was added")
        for column in sorted(set(old_columns) & set(new_columns)):
            a, b = old_columns[column], new_columns[column]
            label = f"{name}.{column}"
            if a.type != b.type:
                if b.type.upper() in _WIDENINGS.get(a.type.upper(), set()):
                    add(Bump.MINOR, f"{label}: type widened from {a.type} to {b.type}")
                else:
                    add(Bump.MAJOR, f"{label}: type changed from {a.type} to {b.type}")
            if not a.nullable and b.nullable:
                add(Bump.MAJOR, f"{label}: can now be NULL")
            elif a.nullable and not b.nullable:
                add(Bump.MINOR, f"{label}: is now guaranteed non-NULL")
            if a.classification != b.classification:
                add(
                    Bump.MAJOR,
                    f"{label}: classification changed from {a.classification} "
                    f"to {b.classification}",
                )
            if a.description != b.description:
                add(Bump.PATCH, f"{label}: description changed")
            old_values = a.checks.accepted_values
            new_values = b.checks.accepted_values
            if old_values is not None and (
                new_values is None or set(new_values) - set(old_values)
            ):
                add(Bump.MAJOR, f"{label}: accepted values were widened")
            elif new_values is not None and old_values != new_values:
                add(Bump.MINOR, f"{label}: accepted values were narrowed")
            if a.checks.range != b.checks.range:
                add(Bump.MAJOR, f"{label}: contracted range changed")

    if new.sla.freshness > old.sla.freshness:
        add(Bump.MAJOR, f"SLA weakened: freshness {old.sla.freshness} -> {new.sla.freshness}")
    elif new.sla.freshness < old.sla.freshness:
        add(Bump.MINOR, f"SLA tightened: freshness {old.sla.freshness} -> {new.sla.freshness}")
    if new.sla.schedule > old.sla.schedule:
        add(Bump.MAJOR, f"SLA weakened: schedule {old.sla.schedule} -> {new.sla.schedule}")
    elif new.sla.schedule < old.sla.schedule:
        add(Bump.MINOR, f"SLA tightened: schedule {old.sla.schedule} -> {new.sla.schedule}")
    return changes


def actual_bump(old_version: str, new_version: str) -> Bump:
    old, new = parse_semver(old_version), parse_semver(new_version)
    if new <= old:
        return Bump.NONE
    if new[0] > old[0]:
        return Bump.MAJOR
    if new[1] > old[1]:
        return Bump.MINOR
    return Bump.PATCH
