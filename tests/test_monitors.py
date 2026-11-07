"""SLA monitors: generated from the contract, valid Trino, reproducible, and covering every SLA."""

from __future__ import annotations

import json
from pathlib import Path

import sqlglot
from support import copy_demo, load

from dpf.codegen import compile_product, render_bundle
from dpf.monitors import MONITORS_JSON, MONITORS_SQL, expected_monitor_ids
from dpf.sql.analysis import ProjectAnalysis


def _bundle(root: Path, product: str) -> dict[str, str]:
    project = load(root)
    analysis = ProjectAnalysis(project)
    return render_bundle(project, analysis, compile_product(project, analysis, product, "ci"))


def test_givenDemo_whenCompiled_thenEverySlaHasAMonitorThatParsesAsTrino(root: Path) -> None:
    project = load(root)
    for name in ("customer_intel", "attrition_signals"):
        files = _bundle(root, name)
        document = json.loads(files[MONITORS_JSON])
        ids = [m["id"] for m in document["monitors"]]
        assert ids == expected_monitor_ids(project, project.products[name])
        for monitor in document["monitors"]:
            sqlglot.parse_one(monitor["query"], dialect="trino")
            assert {"id", "product", "output", "query", "threshold", "severity", "owner"} <= set(
                monitor
            )
            assert monitor["schedule"]["every_seconds"] > 0
            assert monitor["query"] in files[MONITORS_SQL]


def test_givenIcebergOutput_whenMonitored_thenUsesSnapshotsMetadataTable(root: Path) -> None:
    document = json.loads(_bundle(root, "customer_intel")[MONITORS_JSON])
    freshness = next(
        m for m in document["monitors"] if m["id"].endswith("customer_profile.freshness")
    )
    assert '"customer_profile$snapshots"' in freshness["query"]
    assert "committed_at" in freshness["query"]
    assert freshness["threshold"]["seconds"] == 30 * 3600
    assert freshness["owner"] == "customer-data@examplebank.test"
    stream = next(m for m in document["monitors"] if m["source"] == "payments.transactions")
    # 15m freshness plus 1h allowed lateness, measured on the declared event time.
    assert stream["threshold"]["seconds"] == 15 * 60 + 3600
    assert '"event_at"' in stream["query"]


def test_givenSameInputs_whenCompiledTwice_thenMonitorsAreByteIdentical(root: Path) -> None:
    first, second = _bundle(root, "customer_intel"), _bundle(root, "customer_intel")
    assert first[MONITORS_JSON] == second[MONITORS_JSON]
    assert first[MONITORS_SQL] == second[MONITORS_SQL]


def test_givenBundle_whenManifestRead_thenMonitorFilesAreListed(root: Path) -> None:
    manifest = json.loads(_bundle(root, "customer_intel")["manifest.json"])
    assert {MONITORS_JSON, MONITORS_SQL, "pii_lineage.json"} <= set(manifest["files"])


def test_givenDefaultConfig_whenArtifactsUnset_thenMonitorsAreOn(tmp_path: Path) -> None:
    from dpf.models import FactoryConfig

    config = FactoryConfig.model_validate({"name": "x", "environments": {"ci": {"catalog": "c"}}})
    assert "monitors" in config.artifacts
    assert copy_demo(tmp_path / "d").is_dir()
