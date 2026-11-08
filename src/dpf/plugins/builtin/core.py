"""The yaml catalog adapter, the bundle artifacts, and the framework's own rules."""

from __future__ import annotations

from typing import Any

from dpf.artifacts import catalog_artifact, docs_artifact, pii_lineage_artifact
from dpf.catalog.yaml_adapter import load_yaml_catalog
from dpf.monitors import monitors_artifact
from dpf.plugins import API_VERSION, Registry, RuleDoc

DPF_API_VERSION = API_VERSION

RULE_DOCS = [
    RuleDoc(
        "GATE000",
        "A gate crashed",
        "This says nothing about the product, but it can't pass until the gate can run.",
        "Read the exception in the finding, then fix the gate or its inputs.",
    ),
    RuleDoc(
        "HOOK001",
        "A plugin hook raised an exception",
        "Hooks only observe, so the run is unaffected. The problem is reported as a warning.",
        "Fix or remove the hook in the named plugin.",
    ),
    RuleDoc("GATE001", "A gate was held back because something it depends on did not pass"),
    RuleDoc("LOAD001", "A required product file is missing", fix="See `dpf init`."),
    RuleDoc("LOAD002", "A YAML file does not match its schema", fix="Fix the named field."),
    RuleDoc("LOAD003", "A YAML file does not parse"),
    RuleDoc("LOAD004", "product.yaml's name differs from its directory"),
    RuleDoc("LOAD005", "Products depend on each other in a cycle"),
]


def register(registry: Registry, options: dict[str, Any]) -> None:
    registry.add_catalog_adapter("yaml", load_yaml_catalog)
    registry.add_artifact("catalog", catalog_artifact)
    registry.add_artifact("docs", docs_artifact)
    registry.add_artifact("monitors", monitors_artifact)
    registry.add_artifact("pii_lineage", pii_lineage_artifact)
    for doc in RULE_DOCS:
        registry.add_rule_doc(doc)
