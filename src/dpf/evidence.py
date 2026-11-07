"""Evidence: the record that says what was proven about a product, and on which exact inputs.

Evidence detects drift and accidental edits. It is not cryptographically signed, so it can't by
itself defend against someone deliberately forging files.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from dpf.errors import FactoryError
from dpf.findings import Status
from dpf.hashing import digest, hash_file
from dpf.pipeline import (
    FULL_PROFILE,
    PipelineRun,
    _applies,
    _context,
    fingerprint,
    plan_pipeline,
    run_pipeline,
    toolchain,
)
from dpf.project import Project
from dpf.sql.analysis import ProjectAnalysis


def evidence_path(project: Project, product: str) -> Path:
    return project.state_dir / "evidence" / f"{product}.json"


def build_evidence(project: Project, product: str, run: PipelineRun) -> dict[str, Any]:
    records = [
        {
            "gate": r.gate_id,
            "uses": r.uses,
            "kind": r.kind.value,
            "status": r.status.value,
            "fingerprint": r.fingerprint,
            "metrics": r.metrics,
            "waived": [
                {"rule": f.rule, "message": f.message, "by": f.waived_by}
                for f in r.findings
                if f.waived_by
            ],
        }
        for r in run.for_product(product)
    ]
    body = {
        "product": product,
        "version": project.products[product].spec.version,
        "product_hash": project.product_hash(product),
        "closure_hash": project.closure_hash(product),
        "toolchain": toolchain(),
        "gates": records,
    }
    return {**body, "evidence_hash": digest(body)}


def write_evidence(project: Project, product: str, run: PipelineRun) -> Path:
    path = evidence_path(project, product)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(build_evidence(project, product, run), indent=2, sort_keys=True) + "\n"
    )
    return path


def prove(project: Project, product: str, env: str | None = None) -> dict[str, Any]:
    """Without re-running gates, check whether the recorded evidence still describes reality."""
    path = evidence_path(project, product)
    if not path.is_file():
        return {"product": product, "valid": False, "problems": ["no evidence: run `dpf verify`"]}
    evidence = json.loads(path.read_text())
    body = {k: v for k, v in evidence.items() if k != "evidence_hash"}
    problems: list[str] = []
    if digest(body) != evidence.get("evidence_hash"):
        problems.append("the evidence file was edited after it was written")
    env_name = env or project.config.verify_environment
    analysis = ProjectAnalysis(project)
    recorded = {g["gate"]: g for g in evidence["gates"]}
    subject = project.products[product]
    for planned in plan_pipeline(project, FULL_PROFILE):
        if not _applies(planned.config, subject):
            continue
        gate_id = planned.config.gate_id
        record = recorded.get(gate_id)
        if record is None:
            problems.append(f"{gate_id}: no recorded result, the pipeline has changed")
            continue
        ctx = _context(project, subject, analysis.of(product), analysis, planned, env_name)
        if fingerprint(planned, ctx) != record["fingerprint"]:
            problems.append(f"{gate_id}: its inputs changed since this was proven")
        if record["status"] != Status.PASSED.value:
            problems.append(f"{gate_id}: recorded as {record['status']}, not passed")
    return {
        "product": product,
        "version": evidence["version"],
        "valid": not problems,
        "problems": problems,
        "evidence_hash": evidence.get("evidence_hash"),
    }


def release(project: Project, product: str, env: str | None = None) -> Path:
    """Cut an immutable release: the full pipeline must pass, on top of released upstreams."""
    subject = project.products[product]
    version = subject.spec.version
    directory = project.releases_dir / product / version
    if directory.exists():
        raise FactoryError(f"{product} {version} is already released")
    for dependency in subject.spec.consumes.products:
        upstream = project.products[dependency.product]
        manifest = project.release_manifest(upstream.name, upstream.spec.version)
        if manifest is None or manifest["product_hash"] != project.product_hash(upstream.name):
            raise FactoryError(
                f"Upstream {upstream.name} {upstream.spec.version} is not released. "
                f"Release it first: dpf release {upstream.name}"
            )
    run = run_pipeline(project, [product], FULL_PROFILE, env)
    results = run.for_product(product)
    failing = [r.gate_id for r in results if r.status is not Status.PASSED]
    if failing or run.load_findings:
        raise FactoryError(
            f"Cannot release {product} {version}. Not passing: {', '.join(failing)}. "
            f"See `dpf verify {product}`."
        )
    directory.mkdir(parents=True)
    evidence = build_evidence(project, product, run)
    (directory / "evidence.json").write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")
    shutil.copy(subject.directory / "contract.yaml", directory / "contract.yaml")
    shutil.copy(subject.directory / "product.yaml", directory / "product.yaml")
    manifest = {
        "product": product,
        "version": version,
        "product_hash": project.product_hash(product),
        "closure_hash": project.closure_hash(product),
        "evidence_hash": evidence["evidence_hash"],
        "reviews": {
            path.stem: hash_file(path)
            for path in sorted((subject.directory / "reviews").glob("*.json"))
        },
    }
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return directory


def ensure_deployable(project: Project, product: str, env: str) -> None:
    """Environments with require_release only accept exactly what was released."""
    if not project.config.environments[env].require_release:
        return
    subject = project.products[product]
    manifest = project.release_manifest(product, subject.spec.version)
    if manifest is None:
        raise FactoryError(
            f"Environment {env!r} requires a release, and {product} {subject.spec.version} "
            f"has none. Run: dpf release {product}"
        )
    if manifest["product_hash"] != project.product_hash(product):
        raise FactoryError(
            f"{product} differs from its released {subject.spec.version}. "
            "Bump the version and release again."
        )
