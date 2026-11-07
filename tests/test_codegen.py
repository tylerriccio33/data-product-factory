from __future__ import annotations

import json
from pathlib import Path

import pytest
import sqlglot
from support import yaml_edit

from dpf.codegen import (
    MANIFEST,
    SQL_FILES,
    as_of_sql,
    compile_product,
    parse_checks,
    render_bundle,
    split_script,
    verify_bundle,
    write_bundle,
)
from dpf.hashing import hash_bytes
from dpf.project import Project
from dpf.sql.analysis import ProjectAnalysis

PRODUCTS = ["customer_intel", "attrition_signals"]


def bundle(project: Project, product: str, env: str = "ci") -> dict[str, str]:
    analysis = ProjectAnalysis(project)
    return render_bundle(project, analysis, compile_product(project, analysis, product, env))


@pytest.mark.parametrize("product", PRODUCTS)
def test_bundle_is_byte_identical_across_two_renders(project: Project, product: str) -> None:
    assert bundle(project, product) == bundle(project, product)


def test_bundle_is_identical_across_separate_project_loads(root: Path) -> None:
    from support import load

    assert bundle(load(root), "customer_intel") == bundle(load(root), "customer_intel")


@pytest.mark.parametrize("product", PRODUCTS)
def test_manifest_hashes_match_file_contents(project: Project, product: str) -> None:
    files = bundle(project, product)
    manifest = json.loads(files[MANIFEST])
    assert set(manifest["files"]) == set(files) - {MANIFEST}
    assert set(SQL_FILES) <= set(manifest["files"])
    for path, digest in manifest["files"].items():
        assert hash_bytes(files[path].encode()) == digest
    assert manifest["product"] == product
    assert manifest["env"] == "ci"


def test_bundle_includes_plugin_artifacts(project: Project) -> None:
    files = bundle(project, "customer_intel")
    assert {"catalog.json", "05_masked_views.sql"} <= set(files) or any(
        "masked" in path for path in files
    )
    masked = next(content for path, content in files.items() if "masked" in path)
    assert "sha256" in masked


def test_verify_bundle_accepts_a_clean_bundle_and_detects_edits(
    project: Project, tmp_path: Path
) -> None:
    files = bundle(project, "customer_intel")
    target = tmp_path / "out"
    write_bundle(target, files)
    assert verify_bundle(target) == []
    (target / "02_build.sql").write_text(files["02_build.sql"] + "-- tampered\n")
    assert verify_bundle(target) == ["02_build.sql was modified after generation"]
    (target / "03_checks.sql").unlink()
    assert "03_checks.sql is missing" in verify_bundle(target)
    (target / MANIFEST).unlink()
    assert "does not exist" in verify_bundle(target)[0]


def test_environment_naming_applies_prefix_and_source_catalogs(project: Project) -> None:
    dev = bundle(project, "customer_intel", "dev")
    ci = bundle(project, "customer_intel", "ci")
    assert '"lake_dev"."dev_wap_customer_intel"' in dev["01_setup.sql"]
    assert "lake_dev.core.customers" in dev["02_build.sql"]
    assert "lake_ci.core.customers" in ci["02_build.sql"]
    assert "lake_dev" not in ci["02_build.sql"]
    assert '"lake_ci"."wap_customer_intel"' in ci["01_setup.sql"]
    assert "dev_prd_customer_intel" in dev["04_publish.sql"]
    assert "dev_" not in ci["04_publish.sql"]


def test_prod_environment_uses_unprefixed_catalogs(project: Project) -> None:
    prod = bundle(project, "customer_intel", "prod")
    assert '"lake"."prd_customer_intel"' in prod["04_publish.sql"]
    assert "lake.core.customers" in prod["02_build.sql"]


def test_as_of_renders_pinned_literal_or_cluster_clock(project: Project) -> None:
    assert as_of_sql("2025-06-01T00:00:00") == "TIMESTAMP '2025-06-01 00:00:00'"
    assert as_of_sql("now") == "CAST(current_timestamp AS TIMESTAMP(6))"
    pinned = bundle(project, "customer_intel", "ci")["02_build.sql"]
    live = bundle(project, "customer_intel", "dev")["02_build.sql"]
    assert "dpf_as_of" not in pinned
    assert "dpf_as_of" not in live
    assert "2025-06-01 00:00:00" in pinned
    assert "CURRENT_TIMESTAMP" in live.upper()
    assert "2025-06-01" not in live


def test_pinned_as_of_changes_the_input_hash(root: Path) -> None:
    from support import load

    before = json.loads(bundle(load(root), "customer_intel")[MANIFEST])["input_hash"]
    yaml_edit(
        root, "factory.yaml", lambda d: d["environments"]["ci"].update(as_of="2025-07-01T00:00:00")
    )
    after = json.loads(bundle(load(root), "customer_intel")[MANIFEST])["input_hash"]
    assert before != after


@pytest.mark.parametrize("product", PRODUCTS)
def test_every_non_nullable_column_and_grain_gets_a_check(project: Project, product: str) -> None:
    analysis = ProjectAnalysis(project)
    compiled = compile_product(project, analysis, product, "ci")
    ids = {check.id for check in compiled.checks}
    for name, output in project.products[product].contract.outputs.items():
        assert f"{name}.grain" in ids
        assert f"{name}.min_rows" in ids
        for column in output.columns:
            if not column.nullable:
                assert f"{name}.{column.name}.not_null" in ids
            if column.checks.accepted_values is not None:
                assert f"{name}.{column.name}.accepted_values" in ids
            if column.checks.range is not None:
                assert f"{name}.{column.name}.range" in ids
            if column.checks.references is not None:
                assert f"{name}.{column.name}.references" in ids
        for custom in output.checks:
            assert f"{name}.{custom.name}" in ids


def test_stream_sources_get_freshness_checks(project: Project) -> None:
    compiled = compile_product(project, ProjectAnalysis(project), "customer_intel", "ci")
    freshness = {c.id for c in compiled.checks if c.kind == "freshness"}
    assert freshness == {"sla.freshness.payments.transactions", "sla.freshness.digital.sessions"}


@pytest.mark.parametrize("product", PRODUCTS)
def test_parse_checks_and_split_script_round_trip(project: Project, product: str) -> None:
    analysis = ProjectAnalysis(project)
    compiled = compile_product(project, analysis, product, "ci")
    files = render_bundle(project, analysis, compiled)
    parsed = parse_checks(files["03_checks.sql"])
    assert [meta["id"] for meta, _ in parsed] == [c.id for c in compiled.checks]
    assert [sql for _, sql in parsed] == [c.sql for c in compiled.checks]
    assert [meta["severity"] for meta, _ in parsed] == [c.severity.value for c in compiled.checks]
    assert split_script(files["01_setup.sql"]) == compiled.setup_statements
    assert split_script(files["02_build.sql"]) == compiled.build_statements
    assert split_script(files["04_publish.sql"]) == compiled.publish_statements


@pytest.mark.parametrize("product", PRODUCTS)
@pytest.mark.parametrize("env", ["ci", "dev", "prod"])
def test_every_generated_statement_parses_as_trino(
    project: Project, product: str, env: str
) -> None:
    files = bundle(project, product, env)
    statements = [
        statement
        for name in (SQL_FILES[0], SQL_FILES[1], SQL_FILES[3])
        for statement in split_script(files[name])
    ]
    statements += [sql for _, sql in parse_checks(files[SQL_FILES[2]])]
    assert len(statements) > 20
    for statement in statements:
        assert sqlglot.parse_one(statement, dialect="trino") is not None
    masked = next(content for path, content in files.items() if "masked" in path)
    assert sqlglot.parse(masked, dialect="trino")


def test_published_tables_use_contract_types_and_table_properties(project: Project) -> None:
    build = bundle(project, "customer_intel")["02_build.sql"]
    assert '"deposit_balance" DECIMAL(18, 2)' in build
    assert "partitioning = ARRAY['bucket(customer_id, 32)']" in build
    assert "format = 'PARQUET'" in build


def test_publish_script_comments_every_documented_column(project: Project) -> None:
    publish = bundle(project, "customer_intel")["04_publish.sql"]
    assert publish.count("COMMENT ON COLUMN") == sum(
        len(o.columns) for o in project.products["customer_intel"].contract.outputs.values()
    )
