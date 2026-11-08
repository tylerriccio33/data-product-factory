from __future__ import annotations

from typing import Any

import pytest
import sqlglot
from sqlglot.optimizer.qualify import qualify

from dpf.project import Project
from dpf.sql.analysis import ProjectAnalysis, column_lineage
from dpf.sql.grain import derive_keys, proves_grain
from dpf.sql.types import canonical_type, infer_output_types

SCHEMA: dict[str, Any] = {
    "t": {"id": "int", "a": "int", "b": "varchar", "d": "date"},
    "u": {"id": "int", "x": "int"},
    "w": {"k": "int", "id": "int"},
    "m": {"amt": "decimal(18, 2)"},
}
KEYS = {"t": {frozenset({"id"})}, "u": {frozenset({"id"})}, "w": {frozenset({"k"})}}
TYPES: dict[str, dict[str, str | None]] = {
    "t": {"id": "INTEGER", "a": "INTEGER", "b": "VARCHAR", "d": "DATE"},
    "u": {"id": "INTEGER", "x": "BIGINT"},
    "m": {"amt": "DECIMAL(18, 2)"},
}


def _qualified(sql: str, dialect: str = "trino") -> sqlglot.exp.Query:
    result = qualify(
        sqlglot.parse_one(sql, dialect=dialect),
        schema=SCHEMA,
        dialect=dialect,
        quote_identifiers=False,
    )
    assert isinstance(result, sqlglot.exp.Query)
    return result


def keys(sql: str, dialect: str = "trino") -> set[frozenset[str]]:
    return derive_keys(_qualified(sql, dialect), lambda fqn: KEYS.get(fqn, set()))


def types(sql: str) -> dict[str, str | None]:
    return infer_output_types(_qualified(sql), lambda fqn: TYPES.get(fqn, {}))


# --- Grain prover ----------------------------------------------------------------------------


def test_group_by_makes_the_grouped_columns_unique() -> None:
    assert keys("SELECT a, count(*) AS n FROM t GROUP BY a") == {frozenset({"a"})}


def test_group_by_on_an_unprojected_column_proves_nothing() -> None:
    assert keys("SELECT count(*) AS n FROM t GROUP BY a") == set()


def test_group_by_all_uses_the_non_aggregate_projections() -> None:
    assert keys("SELECT a, b, count(*) AS n FROM t GROUP BY ALL") == {frozenset({"a", "b"})}


def test_distinct_makes_the_whole_row_unique() -> None:
    assert keys("SELECT DISTINCT a, b FROM t") == {frozenset({"a", "b"})}


def test_row_number_subquery_filtered_to_one_makes_the_partition_unique() -> None:
    sql = """SELECT a, b FROM (
      SELECT a, b, row_number() OVER (PARTITION BY a ORDER BY b) AS rn FROM t
    ) AS d WHERE rn = 1"""
    assert frozenset({"a"}) in keys(sql)


def test_row_number_subquery_filtered_to_two_proves_nothing() -> None:
    sql = """SELECT a, b FROM (
      SELECT a, b, row_number() OVER (PARTITION BY a ORDER BY b) AS rn FROM t
    ) AS d WHERE rn = 2"""
    assert frozenset({"a"}) not in keys(sql)


def test_row_number_key_must_be_projected_by_the_outer_query() -> None:
    sql = """SELECT b FROM (
      SELECT a, b, row_number() OVER (PARTITION BY a ORDER BY b) AS rn FROM t
    ) AS d WHERE rn = 1"""
    assert frozenset({"a"}) not in keys(sql)


def test_plain_select_keeps_the_source_key() -> None:
    assert keys("SELECT id, a FROM t") == {frozenset({"id"})}
    assert keys("SELECT a FROM t") == set()


def test_aliased_key_is_tracked_under_its_new_name() -> None:
    assert keys("SELECT id AS pk, a FROM t") == {frozenset({"pk"})}


def test_to_one_join_preserves_the_left_key() -> None:
    assert keys("SELECT t.id, u.x FROM t JOIN u ON u.id = t.id") == {frozenset({"id"})}
    assert keys("SELECT t.id, u.x FROM t LEFT JOIN u ON u.id = t.id") == {frozenset({"id"})}


def test_to_many_join_loses_the_key() -> None:
    assert keys("SELECT t.id, w.k FROM t JOIN w ON w.id = t.id") == set()


def test_join_on_a_non_equality_loses_the_key() -> None:
    assert keys("SELECT t.id, u.x FROM t JOIN u ON u.id > t.id") == set()


def test_full_and_cross_joins_lose_the_key() -> None:
    assert keys("SELECT t.id, u.x FROM t FULL JOIN u ON u.id = t.id") == set()
    assert keys("SELECT t.id, u.x FROM t CROSS JOIN u") == set()
    assert keys("SELECT t.id, u.x FROM t RIGHT JOIN u ON u.id = t.id") == set()


def test_keys_flow_through_ctes_and_subqueries() -> None:
    sql = "WITH g AS (SELECT a, count(*) AS n FROM t GROUP BY a) SELECT a, n FROM g"
    assert keys(sql) == {frozenset({"a"})}


def test_union_query_has_no_provable_keys() -> None:
    assert keys("SELECT id FROM t UNION ALL SELECT id FROM u") == set()


def test_a_unique_subset_proves_a_larger_grain() -> None:
    assert proves_grain({frozenset({"a"})}, ["a", "b"])
    assert proves_grain({frozenset({"a", "b"})}, ["b", "a"])
    assert not proves_grain({frozenset({"a", "b"})}, ["a"])
    assert not proves_grain(set(), ["a"])
    assert not proves_grain({frozenset()}, ["a"])


# --- Type inference --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        ("int", "INTEGER"),
        ("bigint", "BIGINT"),
        ("decimal(18,2)", "DECIMAL(18, 2)"),
        ("DECIMAL(18, 2)", "DECIMAL(18, 2)"),
        ("timestamp(6)", "TIMESTAMP(6)"),
        ("varchar", "VARCHAR"),
        ("double", "DOUBLE"),
    ],
)
def test_canonical_type_normalizes_spelling(declared: str, expected: str) -> None:
    assert canonical_type(declared) == expected


def test_types_of_columns_literals_and_casts() -> None:
    result = types(
        "SELECT id, b, 'x' AS s, 1 AS n, true AS flag, CAST(a AS DECIMAL(10, 2)) AS money, "
        "TRY_CAST(b AS BIGINT) AS tc FROM t"
    )
    assert result == {
        "id": "INTEGER",
        "b": "VARCHAR",
        "s": "VARCHAR",
        "n": "INTEGER",
        "flag": "BOOLEAN",
        "money": "DECIMAL(10, 2)",
        "tc": "BIGINT",
    }


def test_types_of_aggregates_and_comparisons() -> None:
    result = types(
        "SELECT count(*) AS c, max(a) AS m, min(d) AS lo, sum(a) AS total, a > 1 AS gt, "
        "b IS NULL AS isnull, b IN ('x') AS inn FROM t"
    )
    assert result == {
        "c": "BIGINT",
        "m": "INTEGER",
        "lo": "DATE",
        "total": "BIGINT",
        "gt": "BOOLEAN",
        "isnull": "BOOLEAN",
        "inn": "BOOLEAN",
    }


def test_coalesce_and_case_need_every_branch_to_agree() -> None:
    result = types(
        "SELECT coalesce(a, 0) AS c1, coalesce(a, id) AS c2, coalesce(b, a) AS c3, "
        "CASE WHEN a > 1 THEN 'x' ELSE 'y' END AS k1, "
        "CASE WHEN a > 1 THEN 'x' ELSE a END AS k2, "
        "CASE WHEN a > 1 THEN 'x' END AS k3 FROM t"
    )
    assert result["c1"] == "INTEGER"
    assert result["c2"] == "INTEGER"
    assert result["c3"] is None
    assert result["k1"] == "VARCHAR"
    assert result["k2"] is None
    assert result["k3"] == "VARCHAR"


def test_unknown_expressions_and_functions_are_not_guessed() -> None:
    result = types("SELECT a + 1 AS plus, upper(b) AS up FROM t")
    assert result == {"plus": None, "up": None}


def test_types_flow_through_ctes_and_union() -> None:
    assert types("WITH c AS (SELECT a FROM t) SELECT a FROM c") == {"a": "INTEGER"}
    assert types("SELECT a AS v FROM t UNION ALL SELECT a AS v FROM t") == {"v": "INTEGER"}
    assert types("SELECT a AS v FROM t UNION ALL SELECT b AS v FROM t") == {"v": None}


def test_union_columns_have_lineage_from_both_branches() -> None:
    lineage = column_lineage(_qualified("SELECT a AS v FROM t UNION ALL SELECT x AS v FROM u"))
    assert {str(r) for r in lineage["v"]} == {"t.a", "u.x"}


# --- Lineage through CTEs and sibling models ---------------------------------------------------


def test_lineage_follows_a_cte() -> None:
    lineage = column_lineage(
        _qualified("WITH c AS (SELECT a AS renamed FROM t) SELECT renamed AS final FROM c")
    )
    assert {str(r) for r in lineage["final"]} == {"t.a"}


def test_lineage_of_derived_columns_includes_every_input() -> None:
    lineage = column_lineage(_qualified("SELECT a + id AS s FROM t"))
    assert {str(r) for r in lineage["s"]} == {"t.a", "t.id"}


def test_demo_lineage_passes_through_sibling_models_to_sources(project: Project) -> None:
    analysis = ProjectAnalysis(project).of("customer_intel")
    profile = analysis.lineage["customer_profile"]
    assert {str(r) for r in profile["email"]} == {"source.core.customers.email"}
    assert "source.core.accounts.current_balance" in {str(r) for r in profile["deposit_balance"]}
    assert {str(r) for r in profile["last_session_at"]} == {"source.digital.sessions.started_at"}
    assert {str(r) for r in profile["spend_90d_amount"]} == {
        "source.payments.transactions.amount",
        "source.payments.transactions.direction",
    }
    assert profile["complaint_count_180d"] == set()  # COUNT(*) reads no column
    assert not any(str(r).startswith("model.") for refs in profile.values() for r in refs)


def test_demo_lineage_through_a_cte_reaches_the_upstream_product(project: Project) -> None:
    analysis = ProjectAnalysis(project).of("attrition_signals")
    lineage = analysis.lineage["attrition_features"]
    assert {str(r) for r in lineage["days_since_last_txn"]} == {
        "product.customer_intel.customer_profile.last_txn_at"
    }
    assert {str(r) for r in lineage["warning_sign_count"]} == {
        "product.customer_intel.customer_profile.last_txn_at",
        "product.customer_intel.customer_profile.session_count_30d",
        "product.customer_intel.customer_profile.complaint_count_180d",
        "product.customer_intel.customer_profile.inflow_90d_amount",
        "product.customer_intel.customer_profile.spend_90d_amount",
    }


def test_demo_models_have_provable_keys_and_types(project: Project) -> None:
    analysis = ProjectAnalysis(project).of("customer_intel")
    profile = analysis.models["customer_profile"]
    assert frozenset({"customer_id"}) in profile.keys
    assert profile.types["deposit_balance"] == "DECIMAL(18, 2)"
    assert profile.types["last_txn_at"] == "TIMESTAMP(6)"
    holdings = analysis.models["product_holdings"]
    assert holdings.keys == {frozenset({"customer_id", "product_type"})}
    assert analysis.order.index("stg_cases") < analysis.order.index("case_rollup")
    assert analysis.order.index("case_rollup") < analysis.order.index("customer_profile")


def test_a_union_model_analyzes_without_crashing(project: Project, root) -> None:
    from support import add_model, load

    add_model(
        root,
        "products/customer_intel",
        "unioned",
        "SELECT customer_id AS c FROM source.core.customers "
        "UNION ALL SELECT customer_id AS c FROM source.core.accounts",
    )
    analysis = ProjectAnalysis(load(root)).of("customer_intel")
    model = analysis.models["unioned"]
    assert model.columns == ["c"]
    assert {str(r) for r in model.lineage["c"]} == {
        "source.core.customers.customer_id",
        "source.core.accounts.customer_id",
    }
    assert model.types["c"] == "VARCHAR"


def test_types_of_sum_and_avg_follow_trino_decimal_rules() -> None:
    result = types("SELECT sum(amt) AS s, avg(amt) AS a, max(amt) AS m, sum(amt + 1) AS u FROM m")
    assert result == {
        "s": "DECIMAL(38, 2)",
        "a": "DECIMAL(18, 2)",
        "m": "DECIMAL(18, 2)",
        "u": None,
    }
