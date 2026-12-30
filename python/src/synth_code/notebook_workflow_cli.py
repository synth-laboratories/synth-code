"""Offline JSON CLI and `/notebook workflow ...` slash handlers."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from synth_code import notebook_person as person
from synth_code import notebook_workflow_bind as workflow_bind
from synth_code.notebook_project import NotebookProject
from synth_code.notebook_workflow_bind import BindingKind
from synth_code.notebook_workflow_dag import (
    ArgumentVerdict,
    LearnerKind,
    StageState,
    WorkflowError,
    WorkflowTemplate,
)

__all__ = ("add_parsers", "dispatch", "extract_params", "format_slash")

_DIGEST_RE = re.compile(r"^[a-f0-9]{64}\Z")
_BUILTIN_TEMPLATES = [
    WorkflowTemplate.THEORY_PROOF.value,
    WorkflowTemplate.EXPERIMENTAL_STUDY.value,
    WorkflowTemplate.HYBRID_RESEARCH.value,
    WorkflowTemplate.ECON_THEORY.value,
]
_CLI_KEYS = (
    "workflow_action",
    "workflow_id",
    "case_dir",
    "title",
    "template",
    "description",
    "stage",
    "state",
    "actor",
    "artifact",
    "note",
    "objection",
    "evidence_ref",
    "override_reason",
    "verdict",
    "learner_kind",
    "expected_package_sha",
    "kind",
    "target",
    "block_id",
)


def add_parsers(commands: Any) -> None:
    """Attach `workflow` subcommands under `synth-code notebook` and `/notebook`."""
    wf_parser = commands.add_parser("workflow", help="Research workflow state machines & DAGs")
    sub = wf_parser.add_subparsers(dest="workflow_action", required=True)
    sub.add_parser("list", help="List workflows for this project")

    create_p = sub.add_parser("create", help="Create a research workflow DAG")
    create_p.add_argument("--title", required=True)
    create_p.add_argument("--template", default=WorkflowTemplate.THEORY_PROOF.value, choices=_BUILTIN_TEMPLATES)
    create_p.add_argument("--description", default="")

    status_p = sub.add_parser("status", help="Show full workflow state and remaining summary")
    status_p.add_argument("workflow_id")

    rem_p = sub.add_parser("remaining", help="Show actionable frontier and remaining stages")
    rem_p.add_argument("workflow_id")

    adv_p = sub.add_parser("advance", help="Record an immutable stage attempt / state transition")
    adv_p.add_argument("workflow_id")
    adv_p.add_argument("--stage", required=True)
    adv_p.add_argument("--state", required=True, choices=[s.value for s in StageState])
    adv_p.add_argument("--actor")
    adv_p.add_argument("--artifact")
    adv_p.add_argument("--note", default="")
    adv_p.add_argument("--objection")
    adv_p.add_argument("--evidence-ref")
    adv_p.add_argument("--override-reason")
    adv_p.add_argument("--verdict", choices=[v.value for v in ArgumentVerdict])
    adv_p.add_argument("--learner-kind", choices=[k.value for k in LearnerKind])
    adv_p.add_argument("--expected-package-sha")

    bind_p = sub.add_parser("bind", help="Bind a stage to a Lean decl, file, or experiment")
    bind_p.add_argument("workflow_id")
    bind_p.add_argument("--stage", required=True)
    bind_p.add_argument("--kind", required=True, choices=[k.value for k in BindingKind])
    bind_p.add_argument("--target", required=True)
    bind_p.add_argument("--block-id")

    sync_p = sub.add_parser("sync", help="Sync bound stages against live local evidence")
    sync_p.add_argument("workflow_id")

    imp_p = sub.add_parser("import-case", help="Import an offline case directory")
    imp_p.add_argument("case_dir")
    imp_p.add_argument("--template", default=WorkflowTemplate.ECON_THEORY.value, choices=_BUILTIN_TEMPLATES)
    imp_p.add_argument("--title")

    del_p = sub.add_parser("delete", help="Delete a workflow")
    del_p.add_argument("workflow_id")


def extract_params(args: Mapping[str, Any]) -> dict[str, Any]:
    """Extract workflow CLI arguments from parsed argparse namespace dict."""
    return {key: args[key] for key in _CLI_KEYS if key in args and args[key] is not None}


def dispatch(project: NotebookProject, owner: Path, params: Mapping[str, Any]) -> dict[str, Any]:
    """Execute a `workflow` CLI/slash verb against a local notebook project."""
    verb = params.get("workflow_action")
    if verb == "list":
        return workflow_bind.handle(project, owner, "list", {})
    if verb == "create":
        return workflow_bind.handle(
            project, owner, "create",
            {
                "title": params.get("title"),
                "template": params.get("template", WorkflowTemplate.THEORY_PROOF.value),
                "description": params.get("description", ""),
            },
        )
    if verb == "status":
        return workflow_bind.handle(project, owner, "get", {"workflow_id": params.get("workflow_id")})
    if verb == "remaining":
        return workflow_bind.handle(project, owner, "remaining", {"workflow_id": params.get("workflow_id")})
    if verb == "advance":
        payload: dict[str, Any] = {
            "workflow_id": params.get("workflow_id"),
            "stage_id": params.get("stage"),
            "state": params.get("state"),
            "actor": person.unverified(params.get("actor")),
            "verdict_note": params.get("note", ""),
        }
        for src, dst in (
            ("objection", "objection"),
            ("evidence_ref", "evidence_ref"),
            ("override_reason", "override_reason"),
            ("verdict", "verdict"),
            ("learner_kind", "learner_kind"),
            ("expected_package_sha", "expected_package_sha256"),
        ):
            if params.get(src) is not None:
                payload[dst] = params[src]
        artifact = params.get("artifact")
        if isinstance(artifact, str) and artifact.strip():
            cleaned = artifact.strip()
            payload["artifact_sha256" if _DIGEST_RE.fullmatch(cleaned) else "artifact_path"] = cleaned
        return workflow_bind.handle(project, owner, "advance", payload)
    if verb == "bind":
        return workflow_bind.handle(
            project, owner, "bind",
            {
                "workflow_id": params.get("workflow_id"),
                "stage_id": params.get("stage"),
                "kind": params.get("kind"),
                "target": params.get("target"),
                "block_id": params.get("block_id"),
            },
        )
    if verb == "sync":
        return workflow_bind.handle(project, owner, "sync", {"workflow_id": params.get("workflow_id")})
    if verb == "import-case":
        return workflow_bind.handle(
            project, owner, "import_case",
            {
                "case_dir": params.get("case_dir"),
                "template": params.get("template", WorkflowTemplate.ECON_THEORY.value),
                "title": params.get("title"),
            },
        )
    if verb == "delete":
        return workflow_bind.handle(project, owner, "delete", {"workflow_id": params.get("workflow_id")})
    raise WorkflowError("unknown_workflow_verb", f"unknown workflow verb {verb!r}")


def format_slash(report: Mapping[str, Any]) -> str:
    """Concise terminal formatting for `/notebook workflow ...`."""
    if "workflows" in report:
        rows = report["workflows"]
        if not rows:
            return "No workflows"
        return "\n".join(
            f"{row['workflow_id']} · {row['title']} ({row['completed_count']}/{row['total_count']})"
            for row in rows
        )
    if report.get("deleted"):
        return f"Deleted workflow {report['workflow_id']}"
    rem = report.get("remaining") if isinstance(report.get("remaining"), Mapping) else report
    frontier = ", ".join(item["stage_id"] for item in rem.get("actionable_frontier") or ()) or "none"
    next_gate = rem.get("next_unmet_gate")
    gate_label = next_gate["stage_id"] if isinstance(next_gate, Mapping) else "complete"
    return f"Workflow · {rem['title']} ({rem['completed_count']}/{rem['total_count']}) · next={gate_label} · frontier={frontier}"
