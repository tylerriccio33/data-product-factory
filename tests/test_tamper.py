"""Every rule must fire when its defect is introduced into a copy of the demo."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from _pytest.mark.structures import ParameterSet
from support import (
    AS,
    CI,
    add_model,
    column,
    fast,
    findings_of,
    remove,
    rules,
    sub,
    write,
    yaml_edit,
)

from dpf.findings import Severity

Tamper = Callable[[Path], None]


@dataclass(frozen=True)
class Case:
    rule: str
    tamper: Tamper
    severity: Severity = Severity.ERROR
    note: str = ""
    xfail: str = ""

    def param(self) -> ParameterSet:
        marks = [pytest.mark.xfail(reason=self.xfail, strict=True)] if self.xfail else []
        return pytest.param(
            self, id=f"{self.rule}-{self.note}" if self.note else self.rule, marks=marks
        )


def outputs(document: dict) -> dict:
    return document["outputs"]


def _contract(product: str, change: Callable[[dict], None]) -> Tamper:
    return lambda root: yaml_edit(root, f"products/{product}/contract.yaml", change)


def _product_yaml(product: str, change: Callable[[dict], None]) -> Tamper:
    return lambda root: yaml_edit(root, f"products/{product}/product.yaml", change)


def _model(name: str, sql: str, product: str = CI) -> Tamper:
    return lambda root: add_model(root, product, name, sql)


def _replace(path: str, old: str, new: str) -> Tamper:
    return lambda root: sub(root, path, old, new)


def _drop_column(output: str, name: str) -> Callable[[dict], None]:
    def change(document: dict) -> None:
        columns = outputs(document)[output]["columns"]
        outputs(document)[output]["columns"] = [c for c in columns if c["name"] != name]

    return change


def _set(output: str, name: str, **values: object) -> Callable[[dict], None]:
    def change(document: dict) -> None:
        column(outputs(document)[output], name).update(values)

    return change


def _custom_check_on_source(document: dict) -> None:
    outputs(document)["attrition_features"]["checks"] = [
        {
            "name": "reads_outside",
            "description": "A check that reads a table this product never declared.",
            "sql": "SELECT customer_id FROM source.core.customers",
        }
    ]


def _layout(document: dict) -> None:
    outputs(document)["product_holdings"]["table"] = {"partitioning": ["bucket(nope, 8)"]}


def _grain(document: dict) -> None:
    outputs(document)["product_holdings"]["grain"] = ["customer_id"]


def _sla(**values: str) -> Callable[[dict], None]:
    def change(document: dict) -> None:
        document["sla"].update(values)

    return change


def _drop_use_case(document: dict) -> None:
    document["use_cases"] = document["use_cases"][:1]


def _bump(version: str) -> Callable[[dict], None]:
    def change(document: dict) -> None:
        document["version"] = version

    return change


def _break_check(document: dict) -> None:
    check = outputs(document)["customer_profile"]["checks"][0]
    check["sql"] = check["sql"].replace("WHERE card_limit > 0", "WHERE nonexistent_col > 0")


def _no_outputs(document: dict) -> None:
    document["outputs"] = {}


def _drop_output(name: str) -> Callable[[dict], None]:
    def change(document: dict) -> None:
        document["outputs"].pop(name)

    return change


def _short_description(document: dict) -> None:
    column(outputs(document)["customer_profile"], "state")["description"] = "short"


def _pii_to_internal(document: dict) -> None:
    column(outputs(document)["customer_profile"], "email")["classification"] = "internal"


def _deposit_becomes_pii(document: dict) -> None:
    column(outputs(document)["customer_profile"], "deposit_balance")["classification"] = "pii"


def _loan_balance_double(document: dict) -> None:
    column(outputs(document)["customer_profile"], "loan_balance")["type"] = "DOUBLE"


LOAN_AS_DOUBLE = _replace(
    f"{CI}/models/customer_profile.sql",
    "cast(coalesce(a.loan_balance, 0) AS DECIMAL(18, 2)) AS loan_balance",
    "cast(coalesce(a.loan_balance, 0) AS DOUBLE) AS loan_balance",
)


def _both(*tampers: Tamper) -> Tamper:
    def apply(root: Path) -> None:
        for tamper in tampers:
            tamper(root)

    return apply


CASES = [
    # --- Parsing and structure of the SQL ---------------------------------------------------
    Case("SQL001", _model("broken", "SELECT (1 +")),
    Case("SQL002", _model("ddl", "CREATE TABLE t AS SELECT 1 AS x"), note="ddl"),
    Case("SQL002", _model("two", "SELECT 1; SELECT 2"), note="two-statements"),
    Case(
        "SQL003",
        _both(
            _model("loop_a", "SELECT x FROM loop_b"),
            _model("loop_b", "SELECT x FROM loop_a"),
        ),
    ),
    Case(
        "SQL004",
        _replace(f"{CI}/models/customer_profile.sql", "source.core.customers", "source.core.nope"),
        note="unknown-source",
    ),
    Case("SQL004", _model("bad_ref", "SELECT 1 AS x FROM foo.bar.baz"), note="invalid-name"),
    Case("SQL004", _model("ghost", "SELECT x FROM no_such_model"), note="unknown-model"),
    Case("SQL005", _model("tf", "SELECT x FROM some_function(1) AS t(x)")),
    Case(
        "SQL006",
        _product_yaml("customer_intel", lambda d: d["consumes"]["sources"].remove("core.accounts")),
    ),
    Case(
        "SQL007",
        _product_yaml(
            "attrition_signals", lambda d: d["consumes"]["sources"].append("core.customers")
        ),
        Severity.WARNING,
    ),
    Case(
        "SQL008",
        _replace(
            f"{CI}/models/case_rollup.sql",
            "AND opened_at < dpf_as_of()",
            "AND opened_at < current_timestamp",
        ),
        note="current_timestamp",
    ),
    Case(
        "SQL008",
        _model("rnd", "SELECT random() AS r FROM source.core.customers"),
        note="random",
    ),
    Case(
        "SQL009",
        lambda root: write(
            root, f"{CI}/models/product_holdings.sql", "SELECT * FROM source.core.accounts"
        ),
    ),
    Case(
        "SQL010",
        _replace(
            f"{CI}/models/transaction_rollup.sql", "direction = 'debit'", "directionx = 'debit'"
        ),
    ),
    Case(
        "SQL012",
        _model(
            "rn",
            "SELECT row_number() OVER (PARTITION BY customer_id) AS rn FROM source.core.accounts",
        ),
        note="row_number",
    ),
    Case(
        "SQL012",
        _model(
            "av", "SELECT any_value(status) AS s FROM source.core.accounts GROUP BY customer_id"
        ),
        note="any_value",
    ),
    Case(
        "SQL013",
        _replace(
            f"{CI}/models/stg_cases.sql",
            "cast(case_ref AS VARCHAR) AS case_id",
            "case_ref AS case_id",
        ),
        note="uncast-column",
    ),
    Case(
        "SQL013",
        _model(
            "raw_reader", "SELECT CAST(case_ref AS VARCHAR) AS c FROM source.servicing.raw_cases"
        ),
        note="not-staging",
    ),
    Case(
        "SQL014",
        _model(
            "account_rollup_copy",
            "WITH account_rollup AS (SELECT 1 AS x) SELECT x FROM account_rollup",
        ),
    ),
    Case(
        "SQL015",
        _model(
            "cross",
            "SELECT a.customer_id FROM source.core.customers AS a "
            "CROSS JOIN source.core.accounts AS b",
        ),
        Severity.WARNING,
    ),
    # --- Style (sqlfluff) --------------------------------------------------------------------
    Case(
        "FLUFF.LT01",
        _replace(
            f"{CI}/models/account_rollup.sql",
            "FROM source.core.accounts",
            "FROM  source.core.accounts",
        ),
    ),
    Case("FLUFF.PRS", _model("fluff_broken", "SELECT (1 +\n"), note="parse-failure"),
    # --- Semantics ---------------------------------------------------------------------------
    Case(
        "SEM001",
        _replace(
            f"{CI}/models/customer_profile.sql",
            "WHERE c.closed_at IS NULL",
            "WHERE c.closed_at IS NULL AND a.open_account_count > 0",
        ),
    ),
    Case(
        "SEM002",
        _model(
            "not_in",
            "SELECT customer_id FROM source.core.customers "
            "WHERE customer_id NOT IN (SELECT customer_id FROM source.core.accounts)",
        ),
        Severity.WARNING,
    ),
    Case(
        "SEM003",
        _model(
            "mismatch",
            "SELECT c.customer_id FROM source.core.customers AS c "
            "JOIN source.digital.sessions AS a ON c.customer_id = a.duration_seconds",
        ),
    ),
    Case(
        "SEM004",
        _model(
            "chasm",
            "SELECT SUM(a.current_balance) AS s FROM source.core.accounts AS a "
            "JOIN source.payments.transactions AS t ON t.account_id = a.account_id",
        ),
    ),
    Case(
        "SEM005",
        _model("eqnull", "SELECT customer_id FROM source.core.customers WHERE closed_at = NULL"),
    ),
    # --- Trino specifics ---------------------------------------------------------------------
    Case(
        "TRINO001",
        _model("intdiv", "SELECT duration_seconds / 60 AS minutes FROM source.digital.sessions"),
    ),
    Case(
        "TRINO002",
        _model(
            "strdate",
            "SELECT customer_id FROM source.core.customers WHERE onboarded_at > '2024-01-01'",
        ),
    ),
    Case(
        "TRINO003",
        _model(
            "ungrouped",
            "SELECT state, COUNT(*) AS n FROM source.core.customers GROUP BY segment",
        ),
    ),
    # --- Contract ----------------------------------------------------------------------------
    Case("CONTRACT001", _contract("customer_intel", _no_outputs), note="no-outputs"),
    Case(
        "CONTRACT001",
        lambda root: remove(root, f"{CI}/models/product_holdings.sql"),
        note="output-without-model",
    ),
    Case(
        "CONTRACT002",
        _contract("customer_intel", _drop_column("customer_profile", "state")),
        note="missing",
    ),
    Case(
        "CONTRACT002",
        _replace(
            f"{CI}/models/customer_profile.sql", "  c.state,\n", "  c.state,\n  c.kyc_status,\n"
        ),
        note="extra",
    ),
    Case(
        "CONTRACT003",
        _contract("customer_intel", _set("customer_profile", "tenure_days", type="BIGINT")),
    ),
    Case(
        "CONTRACT004",
        _replace(
            f"{CI}/models/customer_profile.sql",
            "cast(coalesce(a.card_limit, 0) AS DECIMAL(18, 2)) AS card_limit",
            "COALESCE(a.card_limit, 0) AS card_limit",
        ),
    ),
    Case(
        "CONTRACT005",
        _contract("customer_intel", _set("customer_profile", "customer_id", nullable=True)),
        note="nullable-grain",
    ),
    Case(
        "CONTRACT005",
        _contract("customer_intel", _drop_column("product_holdings", "product_type")),
        note="grain-not-in-contract",
    ),
    Case(
        "CONTRACT006",
        _contract("customer_intel", _set("customer_profile", "last_txn_at", nullable=False)),
    ),
    Case("CONTRACT007", _contract("customer_intel", _break_check)),
    # --- Codegen -----------------------------------------------------------------------------
    Case("CG003", _contract("attrition_signals", _custom_check_on_source)),
    Case("CG005", _contract("customer_intel", _layout)),
    # --- Grain and lineage -------------------------------------------------------------------
    Case("GRAIN001", _contract("customer_intel", _grain), note="coarser-grain"),
    Case(
        "GRAIN001",
        _replace(
            f"{CI}/models/customer_profile.sql",
            "LEFT JOIN account_rollup AS a ON a.customer_id = c.customer_id",
            "LEFT JOIN account_rollup AS a ON a.deposit_balance = a.card_balance",
        ),
        note="join-off-key",
    ),
    Case("LINEAGE001", _contract("customer_intel", _pii_to_internal)),
    Case(
        "LINEAGE002",
        _replace(f"{CI}/models/customer_profile.sql", "  c.state,\n", "  c.ssn AS state,\n"),
    ),
    Case("LINEAGE003", _contract("customer_intel", _deposit_becomes_pii)),
    # --- SLA, docs, consumers ----------------------------------------------------------------
    Case("SLA001", _contract("customer_intel", _sla(schedule="3d"))),
    Case("SLA002", _contract("customer_intel", _sla(freshness="20h"))),
    Case(
        "DOC001",
        lambda root: remove(root, f"{CI}/docs/README.md"),
    ),
    Case("DOC002", _replace(f"{AS}/docs/README.md", "## Limitations", "## Caveats")),
    Case("DOC003", _contract("customer_intel", _short_description)),
    Case(
        "DOC004",
        _replace(
            f"{AS}/docs/README.md",
            "## Limitations\n",
            "## Limitations\n\nSee `attrition_features.not_a_column`.\n",
        ),
    ),
    Case("DOC005", _product_yaml("attrition_signals", _drop_use_case)),
    Case(
        "DOC010",
        _replace(
            f"{AS}/docs/README.md",
            "SELECT customer_id, deposit_balance,",
            "SELECT customer_id, nope_col,",
        ),
    ),
    Case("CONSUMER001", _product_yaml("customer_intel", _bump("2.0.0"))),
    Case(
        "CONSUMER002",
        _contract("customer_intel", _drop_column("customer_profile", "deposit_balance")),
        note="column-removed",
    ),
    Case(
        "CONSUMER002",
        _contract("customer_intel", _drop_output("customer_profile")),
        note="output-removed",
    ),
    # --- Bank plugin -------------------------------------------------------------------------
    Case(
        "BANK001",
        _replace(
            f"{CI}/models/account_rollup.sql",
            "  count_if(status <> 'closed') AS open_account_count,",
            "  count_if(status <> 'closed') AS open_account_count,\n"
            "  MAX(account_number) AS card_number,",
        ),
    ),
    Case("BANK002", _both(_contract("customer_intel", _loan_balance_double), LOAN_AS_DOUBLE)),
    Case(
        "BANK003",
        _replace(
            f"{CI}/product.yaml", "owner: customer-data@examplebank.test", "owner: bob@gmail.com"
        ),
    ),
]


@pytest.mark.parametrize("case", [c.param() for c in CASES])
def test_tampering_makes_the_specific_rule_fire(root: Path, case: Case) -> None:
    case.tamper(root)
    run = fast(root)
    fired = findings_of(run, case.rule)
    assert fired, f"{case.rule} did not fire; got {sorted(rules(run))}"
    assert any(f.severity is case.severity for f in fired)
    if case.severity is Severity.ERROR:
        assert run.exit_code == 1


def test_tamper_table_covers_every_required_rule() -> None:
    required = [
        "SQL001",
        "SQL002",
        "SQL004",
        "SQL005",
        "SQL006",
        "SQL007",
        "SQL008",
        "SQL009",
        "SQL010",
        "SQL012",
        "SQL013",
        "SEM001",
        "SEM002",
        "SEM003",
        "SEM004",
        "SEM005",
        "TRINO001",
        "TRINO002",
        "TRINO003",
        "CONTRACT002",
        "CONTRACT003",
        "CONTRACT004",
        "CONTRACT005",
        "CONTRACT006",
        "CONTRACT007",
        "CG003",
        "CG005",
        "GRAIN001",
        "LINEAGE001",
        "LINEAGE002",
        "LINEAGE003",
        "SLA001",
        "SLA002",
        "DOC002",
        "DOC003",
        "DOC004",
        "DOC005",
        "DOC010",
        "CONSUMER001",
        "CONSUMER002",
        "BANK001",
        "BANK002",
        "BANK003",
    ]
    assert set(required) <= {case.rule for case in CASES}
