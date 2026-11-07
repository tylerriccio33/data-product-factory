"""Registers everything the factory ships, using the same API third-party plugins do."""

from __future__ import annotations

from dpf.plugins.registry import Registry


def register_builtins(registry: Registry) -> None:
    from dpf import reporters
    from dpf.artifacts import catalog_artifact, docs_artifact, pii_lineage_artifact
    from dpf.catalog.yaml_adapter import load_yaml_catalog
    from dpf.gates.command import CommandGate
    from dpf.gates.fluff import register_fluff
    from dpf.gates.lint_rules import register_lint_rules
    from dpf.gates.review import AgentReviewGate
    from dpf.gates.runtime import RUNTIME_RULE_DOCS, DuckDbRuntimeGate
    from dpf.gates.static import (
        CodegenVerifyGate,
        ConsumersGate,
        ContractSchemaGate,
        ContractSemverGate,
        DocExamplesGate,
        DocsCoverageGate,
        GrainProofGate,
        LineagePolicyGate,
        LintGate,
        ReleaseImmutableGate,
        SlaBudgetGate,
    )
    from dpf.monitors import monitors_artifact
    from dpf.review import ADVERSARIAL_RUBRIC, SEMANTIC_RUBRIC

    for gate in (
        LintGate,
        CodegenVerifyGate,
        ContractSchemaGate,
        LineagePolicyGate,
        GrainProofGate,
        SlaBudgetGate,
        DocsCoverageGate,
        ContractSemverGate,
        ReleaseImmutableGate,
        ConsumersGate,
        DocExamplesGate,
        AgentReviewGate,
        CommandGate,
        DuckDbRuntimeGate,
    ):
        registry.add_gate(gate)
    for doc in RUNTIME_RULE_DOCS:
        registry.add_rule_doc(doc)
    register_lint_rules(registry)
    register_fluff(registry)
    registry.add_catalog_adapter("yaml", load_yaml_catalog)
    registry.add_artifact("catalog", catalog_artifact)
    registry.add_artifact("docs", docs_artifact)
    registry.add_artifact("monitors", monitors_artifact)
    registry.add_artifact("pii_lineage", pii_lineage_artifact)
    registry.add_rubric(SEMANTIC_RUBRIC)
    registry.add_rubric(ADVERSARIAL_RUBRIC)
    registry.add_reporter("text", reporters.text_report)
    registry.add_reporter("json", reporters.json_report)
    registry.add_reporter("sarif", reporters.sarif_report)
    registry.add_reporter("junit", reporters.junit_report)
    registry.add_reporter("github", reporters.github_report)
