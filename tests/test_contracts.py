from __future__ import annotations

import copy
from collections.abc import Callable

import pytest
import yaml
from support import CI, DEMO, column

from dpf.contracts import Bump, actual_bump, diff_contracts
from dpf.models import Contract, parse_duration, parse_semver

BASE = yaml.safe_load((DEMO / CI / "contract.yaml").read_text())


def contract(change: Callable[[dict], None] | None = None) -> Contract:
    document = copy.deepcopy(BASE)
    if change:
        change(document)
    return Contract.model_validate(document)


def profile(document: dict) -> dict:
    return document["outputs"]["customer_profile"]


def _drop_column(document: dict) -> None:
    profile(document)["columns"] = [c for c in profile(document)["columns"] if c["name"] != "state"]


def _add_column(document: dict) -> None:
    profile(document)["columns"].append(
        {"name": "extra", "type": "VARCHAR", "description": "A new column for testing."}
    )


def _widen_type(document: dict) -> None:
    column(profile(document), "tenure_days")["type"] = "BIGINT"


def _narrow_type(document: dict) -> None:
    column(profile(document), "open_account_count")["type"] = "INTEGER"


def _unrelated_type(document: dict) -> None:
    column(profile(document), "state")["type"] = "INTEGER"


def _nullable(document: dict) -> None:
    column(profile(document), "tenure_days")["nullable"] = True


def _non_null(document: dict) -> None:
    column(profile(document), "state")["nullable"] = False


def _classify(document: dict) -> None:
    column(profile(document), "state")["classification"] = "pii"


def _describe_column(document: dict) -> None:
    column(profile(document), "state")["description"] = "A different explanation of state."


def _describe_output(document: dict) -> None:
    profile(document)["description"] = "A different explanation of the whole output."


def _widen_values(document: dict) -> None:
    column(profile(document), "segment")["checks"]["accepted_values"].append("other")


def _narrow_values(document: dict) -> None:
    column(profile(document), "segment")["checks"]["accepted_values"].remove("private")


def _drop_values(document: dict) -> None:
    column(profile(document), "segment")["checks"].pop("accepted_values")


def _range(document: dict) -> None:
    column(profile(document), "txn_count_90d")["checks"]["range"]["min"] = 5


def _grain(document: dict) -> None:
    profile(document)["grain"] = ["customer_id", "state"]


def _drop_output(document: dict) -> None:
    document["outputs"].pop("product_holdings")


def _add_output(document: dict) -> None:
    document["outputs"]["new_output"] = copy.deepcopy(document["outputs"]["product_holdings"])


def _add_check(document: dict) -> None:
    profile(document)["checks"].append(
        {"name": "another", "description": "x" * 20, "sql": "SELECT 1"}
    )


def _drop_check(document: dict) -> None:
    profile(document)["checks"] = []


def _slower_freshness(document: dict) -> None:
    document["sla"]["freshness"] = "48h"


def _faster_freshness(document: dict) -> None:
    document["sla"]["freshness"] = "24h"


def _slower_schedule(document: dict) -> None:
    document["sla"]["schedule"] = "12h"


def _faster_schedule(document: dict) -> None:
    document["sla"]["schedule"] = "3h"


CASES = [
    (_describe_output, Bump.PATCH),
    (_describe_column, Bump.PATCH),
    (_add_column, Bump.MINOR),
    (_add_output, Bump.MINOR),
    (_widen_type, Bump.MINOR),
    (_non_null, Bump.MINOR),
    (_narrow_values, Bump.MINOR),
    (_add_check, Bump.MINOR),
    (_faster_freshness, Bump.MINOR),
    (_faster_schedule, Bump.MINOR),
    (_drop_column, Bump.MAJOR),
    (_drop_output, Bump.MAJOR),
    (_narrow_type, Bump.MAJOR),
    (_unrelated_type, Bump.MAJOR),
    (_nullable, Bump.MAJOR),
    (_classify, Bump.MAJOR),
    (_widen_values, Bump.MAJOR),
    (_drop_values, Bump.MAJOR),
    (_range, Bump.MAJOR),
    (_grain, Bump.MAJOR),
    (_drop_check, Bump.MAJOR),
    (_slower_freshness, Bump.MAJOR),
    (_slower_schedule, Bump.MAJOR),
]


@pytest.mark.parametrize(("change", "expected"), CASES, ids=[c[0].__name__ for c in CASES])
def test_each_kind_of_change_requires_the_right_bump(
    change: Callable[[dict], None], expected: Bump
) -> None:
    changes = diff_contracts(contract(), contract(change))
    assert changes
    assert max(c.bump for c in changes) == expected, [c.message for c in changes]


def test_identical_contracts_have_no_changes() -> None:
    assert diff_contracts(contract(), contract()) == []


def test_the_required_bump_is_the_largest_change() -> None:
    def many(document: dict) -> None:
        _describe_output(document)
        _add_column(document)
        _drop_column(document)

    assert max(c.bump for c in diff_contracts(contract(), contract(many))) is Bump.MAJOR


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ("1.0.0", "1.0.1", Bump.PATCH),
        ("1.0.0", "1.1.0", Bump.MINOR),
        ("1.0.5", "1.1.0", Bump.MINOR),
        ("1.2.3", "2.0.0", Bump.MAJOR),
        ("1.0.0", "1.0.0", Bump.NONE),
        ("1.1.0", "1.0.9", Bump.NONE),
        ("2.0.0", "1.9.9", Bump.NONE),
    ],
)
def test_actual_bump_classifies_version_moves(old: str, new: str, expected: Bump) -> None:
    assert actual_bump(old, new) is expected


def test_bump_ordering_lets_gates_compare_sizes() -> None:
    assert Bump.NONE < Bump.PATCH < Bump.MINOR < Bump.MAJOR


def test_invalid_versions_are_rejected() -> None:
    with pytest.raises(ValueError, match=r"MAJOR\.MINOR\.PATCH"):
        parse_semver("1.0")
    with pytest.raises(ValueError, match="invalid duration"):
        parse_duration("soon")
