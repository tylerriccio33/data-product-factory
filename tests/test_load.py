from __future__ import annotations

from pathlib import Path

import pytest
from support import AS, CI, fast, remove, sub, write, yaml_edit

from dpf.errors import ConfigError, PluginError
from dpf.findings import Severity
from dpf.pipeline import run_pipeline
from dpf.project import find_root, load_project


def _load_rules(root: Path) -> set[str]:
    run = fast(root)
    assert run.results == [], "load problems must stop the run before any gate"
    assert run.exit_code == 1
    assert all(f.severity is Severity.ERROR for f in run.load_findings)
    return {f.rule for f in run.load_findings}


def test_missing_contract_file_is_load001(root: Path) -> None:
    remove(root, f"{CI}/contract.yaml")
    assert "LOAD001" in _load_rules(root)


def test_unknown_key_is_load002_and_names_the_field(root: Path) -> None:
    sub(
        root, f"{CI}/product.yaml", "domain: consumer-banking", "domain: consumer-banking\nbogus: 1"
    )
    run = fast(root)
    assert {f.rule for f in run.load_findings} == {"LOAD002"}
    assert "bogus" in run.load_findings[0].message


def test_invalid_yaml_is_load003_with_a_line(root: Path) -> None:
    write(root, f"{CI}/contract.yaml", "outputs: [unclosed\nsla: {freshness: 1h}\n")
    run = fast(root)
    finding = next(f for f in run.load_findings if f.rule == "LOAD003")
    assert finding.file == f"{CI}/contract.yaml"
    assert finding.line is not None


def test_directory_name_mismatch_is_load004(root: Path) -> None:
    sub(root, f"{AS}/product.yaml", "name: attrition_signals", "name: something_else")
    assert "LOAD004" in _load_rules(root)


def test_product_cycle_is_load005(root: Path) -> None:
    yaml_edit(
        root,
        f"{CI}/product.yaml",
        lambda d: d["consumes"]["products"].append({"product": "attrition_signals", "major": 1}),
    )
    run = fast(root)
    cycles = [f for f in run.load_findings if f.rule == "LOAD005"]
    assert cycles
    assert "customer_intel" in cycles[0].message
    assert "attrition_signals" in cycles[0].message


def test_malformed_waiver_is_a_load_finding(root: Path) -> None:
    write(root, f"{CI}/waivers.yaml", "- rule: LINEAGE001\n  reason: too short\n")
    assert "LOAD002" in _load_rules(root)


def test_every_malformed_product_is_reported_in_one_run(root: Path) -> None:
    remove(root, f"{CI}/contract.yaml")
    sub(root, f"{AS}/product.yaml", "name: attrition_signals", "name: nope")
    assert {"LOAD001", "LOAD004"} <= _load_rules(root)


def test_missing_catalog_file_is_a_config_error(root: Path) -> None:
    remove(root, "catalogs/core.yaml")
    with pytest.raises(ConfigError, match="file not found"):
        load_project(root)


def test_unknown_factory_key_is_a_config_error(root: Path) -> None:
    sub(root, "factory.yaml", "name: consumer-bank", "name: consumer-bank\nbogus: true")
    with pytest.raises(ConfigError, match=r"factory\.yaml is invalid"):
        load_project(root)


def test_catalog_table_without_columns_is_a_config_error(root: Path) -> None:
    write(
        root,
        "catalogs/core.yaml",
        "tables:\n  customers:\n    physical: lake.core.customers\n",
    )
    with pytest.raises(ConfigError, match="declare columns"):
        load_project(root)


def test_find_root_walks_up_and_fails_cleanly(root: Path, tmp_path: Path) -> None:
    assert find_root(root / CI / "models") == root
    with pytest.raises(ConfigError, match=r"No factory\.yaml"):
        find_root(tmp_path / "elsewhere")


def test_unknown_product_and_environment_are_config_errors(root: Path) -> None:
    project = load_project(root)
    with pytest.raises(ConfigError, match="Unknown product"):
        run_pipeline(project, ["nope"], profile="fast")
    with pytest.raises(ConfigError, match="Unknown environment"):
        run_pipeline(project, profile="fast", env="staging")
    with pytest.raises(ConfigError, match="Unknown pipeline profile"):
        run_pipeline(project, profile="turbo")


def test_missing_plugin_file_is_a_plugin_error(root: Path) -> None:
    remove(root, "plugins/bank_policy.py")
    with pytest.raises(PluginError, match="not found"):
        load_project(root)
