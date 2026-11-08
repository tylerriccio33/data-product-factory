"""Run any external tool, in any language, as a gate: exit 0 passes, anything else is a finding.

Options map a gate id to its command:

    - builtin: command
      options:
        bank.owner_directory: {run: [python3, tools/check_owner.py, "{product_dir}"]}

Before the tool runs, the product's bundle is written to target/<env>/<product>/.
"""

from __future__ import annotations

import shlex
import subprocess
from typing import Any

from pydantic import BaseModel, ConfigDict, RootModel

from dpf.codegen import bundle_dir, write_bundle
from dpf.findings import Finding, GateKind
from dpf.plugins import API_VERSION, Gate, GateContext, Registry, RuleDoc

DPF_API_VERSION = API_VERSION
OUTPUT_LIMIT = 2000


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # argv, or a string split with shlex. Placeholders: {product} {product_dir} {bundle_dir}
    # {version}. No shell is used; it runs from the project root.
    run: list[str] | str
    timeout_seconds: int = 120
    rule: str = "EXT001"


class Commands(RootModel[dict[str, Command]]):
    pass


class CommandGate(Gate):
    kind = GateKind.EXTERNAL
    command = Command(run=[])

    def run(self, ctx: GateContext) -> list[Finding]:
        name = ctx.product.name
        directory = bundle_dir(ctx.project, ctx.env, name)
        write_bundle(directory, ctx.bundle())
        values = {
            "product": name,
            "product_dir": ctx.product.rel_dir,
            "bundle_dir": directory.relative_to(ctx.project.root).as_posix(),
            "version": ctx.product.spec.version,
        }
        run = self.command.run
        argv = shlex.split(run) if isinstance(run, str) else run
        argv = [part.format(**values) for part in argv]
        try:
            # argv comes only from the project's own factory.yaml, and no shell is involved.
            process = subprocess.run(
                argv,
                cwd=ctx.project.root,
                capture_output=True,
                text=True,
                timeout=self.command.timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return [ctx.finding("EXT002", f"{argv[0]} could not complete: {exc}")]
        if process.returncode == 0:
            return []
        output = (process.stdout + process.stderr).strip()[-OUTPUT_LIMIT:]
        message = f"{argv[0]} exited {process.returncode}: {output}"
        return [ctx.finding(self.command.rule, message)]


RULE_DOCS = [
    RuleDoc("EXT001", "An external command gate exited non-zero", fix="Read the tool's output."),
    RuleDoc("EXT002", "An external command gate could not start or timed out"),
]


def register(registry: Registry, options: dict[str, Any]) -> None:
    for gate_id, command in Commands.model_validate(options).root.items():
        summary = f"Run {command.run if isinstance(command.run, str) else shlex.join(command.run)}"
        attrs = {"id": gate_id, "summary": summary, "command": command}
        registry.add_gate(type(f"CommandGate[{gate_id}]", (CommandGate,), attrs))
    for doc in RULE_DOCS:
        registry.add_rule_doc(doc)
