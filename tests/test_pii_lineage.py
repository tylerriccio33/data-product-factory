"""Does lineage see every path by which a tagged source column reaches an output?

The table below was written before the lineage fixes: UNION branches with different names and
UNNEST were blind spots. Each row names a SQL shape, the tagged columns that must be found as
direct influence (they feed the value) and as indirect (they only shape rows or groups).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
from support import AS, CI, add_model, copy_demo, load, sub

from dpf.pii import DIRECT, INDIRECT, Tracer, pii_report
from dpf.sql.analysis import ProjectAnalysis

C = "source.core.customers"


@dataclass(frozen=True)
class Shape:
    id: str
    sql: str
    direct: frozenset[str] = frozenset()
    indirect: frozenset[str] = frozenset()
    # Extra models to add first, as (name, sql).
    models: tuple[tuple[str, str], ...] = ()
    product: str = "customer_intel"
    # Upstream products that must appear in the path.
    crosses: str = ""


def s(*names: str) -> frozenset[str]:
    return frozenset(names)


SHAPES = [
    Shape("rename", f"SELECT ssn AS x FROM {C}", s("ssn")),
    Shape("cast", f"SELECT CAST(ssn AS VARCHAR) AS x FROM {C}", s("ssn")),
    Shape("try_cast", f"SELECT try_cast(ssn AS BIGINT) AS x FROM {C}", s("ssn")),
    Shape("hash", f"SELECT to_hex(sha256(to_utf8(ssn))) AS x FROM {C}", s("ssn")),
    Shape(
        "case_then", f"SELECT CASE WHEN state = 'CA' THEN ssn END AS x FROM {C}", s("ssn", "state")
    ),
    Shape(
        "case_condition",
        f"SELECT CASE WHEN ssn = '1' THEN 'a' ELSE 'b' END AS x FROM {C}",
        s("ssn"),
    ),
    Shape("concat", f"SELECT full_name || '-' || email AS x FROM {C}", s("full_name", "email")),
    Shape("aggregate", f"SELECT state, max(ssn) AS x FROM {C} GROUP BY state", s("ssn")),
    Shape(
        "cte_chain",
        f"WITH a AS (SELECT ssn AS s FROM {C}), b AS (SELECT s AS t FROM a) SELECT t AS x FROM b",
        s("ssn"),
    ),
    Shape("subquery", f"SELECT s AS x FROM (SELECT ssn AS s FROM {C}) q", s("ssn")),
    Shape("scalar_subquery", f"SELECT (SELECT max(ssn) FROM {C}) AS x FROM {C}", s("ssn")),
    Shape(
        "correlated_subquery",
        f"SELECT (SELECT max(d.ssn) FROM {C} AS d WHERE d.state = c.state) AS x FROM {C} AS c",
        s("ssn", "state"),
    ),
    Shape("window", f"SELECT max(ssn) OVER (PARTITION BY state) AS x FROM {C}", s("ssn", "state")),
    Shape("array_and_row", f"SELECT ARRAY[ROW(ssn, state)] AS x FROM {C}", s("ssn", "state")),
    Shape("lambda", f"SELECT transform(ARRAY[1], v -> v + length(ssn)) AS x FROM {C}", s("ssn")),
    Shape("join_using", f"SELECT a.ssn AS x FROM {C} a JOIN {C} b USING (customer_id)", s("ssn")),
    Shape(
        "union_same_name",
        f"SELECT ssn AS x FROM {C} UNION ALL SELECT state AS x FROM {C}",
        s("ssn", "state"),
    ),
    Shape(
        "union_second_branch",
        f"SELECT state AS x FROM {C} UNION ALL SELECT ssn AS y FROM {C}",
        s("ssn", "state"),
    ),
    Shape(
        "union_in_cte",
        f"WITH u AS (SELECT state AS k FROM {C} UNION ALL SELECT ssn AS z FROM {C}) "
        "SELECT k AS x FROM u",
        s("ssn", "state"),
    ),
    Shape(
        "intersect",
        f"SELECT state AS x FROM {C} INTERSECT SELECT ssn AS x FROM {C}",
        s("ssn", "state"),
    ),
    Shape(
        "unnest_of_column",
        f"SELECT u.v AS x FROM {C} AS c CROSS JOIN UNNEST(ARRAY[c.ssn]) AS u(v)",
        s("ssn"),
    ),
    Shape(
        "unnest_of_subquery",
        f"SELECT t.v AS x FROM (SELECT array_agg(ssn) AS arr FROM {C}) q "
        "CROSS JOIN UNNEST(q.arr) AS t(v)",
        s("ssn"),
    ),
    # Indirect: the tagged column never reaches the value.
    Shape("where", f"SELECT state AS x FROM {C} WHERE ssn IS NOT NULL", s("state"), s("ssn")),
    Shape(
        "where_in_subquery",
        f"SELECT state AS x FROM {C} WHERE ssn IN (SELECT ssn FROM {C} WHERE state = 'CA')",
        s("state"),
        s("ssn"),
    ),
    Shape(
        "join_on",
        f"SELECT a.state AS x FROM {C} a JOIN {C} b ON a.ssn = b.ssn",
        s("state"),
        s("ssn"),
    ),
    Shape("group_by", f"SELECT count(*) AS x FROM {C} GROUP BY ssn", s(), s("ssn")),
    Shape(
        "having",
        f"SELECT state AS x FROM {C} GROUP BY state HAVING max(ssn) > '1'",
        s("state"),
        s("ssn"),
    ),
    Shape(
        "where_inside_cte",
        f"WITH f AS (SELECT state AS k FROM {C} WHERE ssn IS NOT NULL) SELECT k AS x FROM f",
        s("state"),
        s("ssn"),
    ),
    # Across models in the product.
    Shape(
        "through_two_models",
        "SELECT t AS x FROM probe_b",
        s("ssn"),
        models=(
            ("probe_a", f"SELECT ssn AS s FROM {C}"),
            ("probe_b", "SELECT CAST(s AS VARCHAR) AS t FROM probe_a"),
        ),
    ),
    Shape(
        "row_filter_in_upstream_model",
        "SELECT state AS x FROM probe_a",
        s("state"),
        s("ssn"),
        models=(("probe_a", f"SELECT state FROM {C} WHERE ssn IS NOT NULL"),),
    ),
    # Across products: attrition_signals consumes customer_intel.
    Shape(
        "consumed_product_column",
        "SELECT email AS x FROM product.customer_intel.customer_profile",
        s("email"),
        product="attrition_signals",
        crosses="product.customer_intel.customer_profile",
    ),
    Shape(
        "consumed_product_row_filter",
        "SELECT customer_id AS x FROM product.customer_intel.customer_profile "
        "WHERE email IS NOT NULL",
        s(),
        s("email"),
        product="attrition_signals",
        crosses="product.customer_intel.customer_profile",
    ),
    Shape(
        "consumed_product_via_cte_and_model",
        "SELECT CAST(n AS VARCHAR) AS x FROM probe_a",
        s("full_name"),
        models=(),
        product="attrition_signals",
        crosses="product.customer_intel.customer_profile",
    ),
]


def _setup(tmp_path: Path, shape: Shape) -> tuple[ProjectAnalysis, Tracer, str]:
    root = copy_demo(tmp_path / "banking")
    directory = CI if shape.product == "customer_intel" else AS
    for name, sql in shape.models:
        add_model(root, directory, name, sql)
    if shape.id == "consumed_product_via_cte_and_model":
        add_model(
            root,
            directory,
            "probe_a",
            "WITH c AS (SELECT full_name AS n FROM product.customer_intel.customer_profile) "
            "SELECT n FROM c",
        )
    else:
        add_model(root, directory, "probe", shape.sql)
    project = load(root)
    analysis = ProjectAnalysis(project)
    return analysis, Tracer(project, analysis), "probe"


@pytest.mark.parametrize("shape", [pytest.param(sh, id=sh.id) for sh in SHAPES])
def test_givenShape_whenTraced_thenTaggedColumnsAreFoundWithRightInfluence(
    tmp_path: Path, shape: Shape
) -> None:
    analysis, tracer, model = _setup(tmp_path, shape)
    if shape.id == "consumed_product_via_cte_and_model":
        model = "probe_a"
        column = "n"
    else:
        column = "x"
    assert not [f for f in analysis.of(shape.product).findings if "probe" in f.message]
    hits = tracer.output_column(shape.product, model, column)
    direct = {h.source.column for h in hits if h.influence == DIRECT}
    indirect = {h.source.column for h in hits if h.influence == INDIRECT}
    assert shape.direct <= direct, f"missed direct {shape.direct - direct}; saw {sorted(direct)}"
    assert shape.indirect <= indirect, f"missed indirect {shape.indirect - indirect}"
    # Something found only as indirect must not also be reported as a direct leak.
    assert not (
        {h.source for h in hits if h.influence == INDIRECT}
        & {h.source for h in hits if h.influence == DIRECT}
    )
    if shape.crosses:
        assert all(
            shape.crosses in h.products
            for h in hits
            if h.source.column in shape.direct | shape.indirect
        )
    # Every path starts at the output column and ends at the source column.
    for hit in hits:
        assert hit.path[-1] == str(hit.source)
        assert hit.path[0].startswith(f"{shape.product}.{model}")


def test_givenDemo_whenReported_thenEveryTaggedColumnIsAccountedFor(project) -> None:
    report = pii_report(project, ProjectAnalysis(project), project.products["customer_intel"])
    by_column = {(c["output"], c["column"]): c for c in report["columns"]}
    assert by_column["customer_profile", "email"]["status"] == "ok"
    assert by_column["customer_profile", "full_name"]["status"] == "ok"
    age = by_column["customer_profile", "age_band"]
    assert age["status"] == "ok"
    assert age["classification"] == "pii"
    assert age["sources"][0]["source"] == "source.core.customers.date_of_birth"
    assert report["summary"]["violation"] == 0


def test_givenAgeBandDowngraded_whenReported_thenItIsAViolationWithNoWayOut(root: Path) -> None:
    sub(
        root,
        f"{CI}/contract.yaml",
        "classification: pii\n    - name: tenure_days",
        "classification: confidential\n    - name: tenure_days",
    )
    project = load(root)
    report = pii_report(project, ProjectAnalysis(project), project.products["customer_intel"])
    age = next(c for c in report["columns"] if c["column"] == "age_band")
    assert age["status"] == "violation"
