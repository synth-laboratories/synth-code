"""Cross-feature Decision Card providers linking Workflow DAGs and Outbound Gate into Needs You."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import notebook_decision_cards as cards_mod
from . import notebook_outbound_gate as outbound_gate
from . import notebook_workflow_bind as workflow_bind
from . import notebook_workflow_dag as workflow_dag
from .notebook_decision_cards import (
    CardAction,
    CardActionStyle,
    CardFact,
    CardKind,
    CardSeverity,
    CardTarget,
    DecisionCard,
    DecisionCardError,
    register_provider,
)
from .notebook_outbound_gate import OutboundGateError
from .notebook_project import NotebookProject
from .notebook_workflow_dag import WorkflowError

__all__ = ("register_builtin_providers",)

_REGISTERED = False


def _digest_str(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _workflow_cards(
    project: NotebookProject, source: NotebookProject, owner: Path, project_id: str, all_projects: bool
) -> list[DecisionCard]:
    del project, all_projects
    try:
        workflows = workflow_dag.list_workflows(source, owner)
    except WorkflowError:
        return []
    out: list[DecisionCard] = []
    for wf in workflows:
        rem = workflow_dag.remaining_work(wf)
        stale = int(rem["stale_count"])
        blocked = int(rem["blocked_count"])
        failed = int(rem["failed_count"])
        frontier_ids = {item["stage_id"] for item in rem["actionable_frontier"]}
        release_ready = "human_release_signoff" in frontier_ids
        if not (stale or blocked or failed or release_ready):
            continue
        wf_id = str(wf["workflow_id"])
        next_gate = rem.get("next_unmet_gate") or {}
        next_label = str(next_gate.get("label") or next_gate.get("stage_id") or "Review")
        severity = CardSeverity.HIGH if (blocked or failed) else CardSeverity.MEDIUM
        status_label = (
            "Workflow blocked" if blocked else (
                "Workflow failed" if failed else (
                    "Workflow stale" if stale else "Release sign-off"
                )
            )
        )
        facts = [
            CardFact("Template", str(wf["template"])),
            CardFact("Progress", f"{rem['completed_count']}/{rem['total_count']}"),
            CardFact("Next gate", next_label),
        ]
        if stale:
            facts.append(CardFact("Stale", str(stale)))
        if blocked:
            facts.append(CardFact("Blocked", str(blocked)))
        if failed:
            facts.append(CardFact("Failed", str(failed)))
        sig = f"{wf_id}:{wf.get('updated_at')}:{stale}:{blocked}:{failed}:{next_label}"
        target_digest = _digest_str(sig)
        out.append(
            DecisionCard(
                id=f"workflow:{wf_id}",
                kind=CardKind.WORKFLOW_GATE,
                severity=severity,
                title=str(wf["title"]),
                subject=next_label,
                status_label=status_label,
                summary_facts=tuple(facts),
                diff_preview=str(next_gate.get("stale_reason") or next_gate.get("last_objection") or ""),
                target=CardTarget("plan", {"reveal": "workflow", "workflow_id": wf_id}),
                actions=(
                    CardAction(
                        "inspect",
                        "Open Workflow",
                        CardActionStyle.PRIMARY.value,
                        "ui/navigate",
                        {"panel": "plan", "reveal": "workflow", "workflow_id": wf_id},
                    ),
                    CardAction(
                        "sync",
                        "Sync bindings",
                        CardActionStyle.SECONDARY.value,
                        "workflow/sync",
                        {"workflow_id": wf_id},
                    ),
                ),
                target_digest=target_digest,
                created_at=str(wf.get("updated_at") or ""),
                project_id=project_id,
            )
        )
    return out


def _resolve_workflow_card(
    project: NotebookProject,
    source: NotebookProject,
    owner: Path,
    card: DecisionCard,
    action: CardAction,
    params: Mapping[str, Any],
) -> Mapping[str, Any] | None:
    del project, params
    if card.kind is not CardKind.WORKFLOW_GATE or action.id != "sync":
        return None
    wf_id = str(action.rpc_params.get("workflow_id") or "")
    try:
        wf, changes = workflow_bind.sync_workflow(source, owner, wf_id)
    except WorkflowError as exc:
        raise DecisionCardError("card_action_failed", str(exc)) from exc
    return {
        "outcome": "synced",
        "workflow_id": wf_id,
        "remaining": workflow_dag.remaining_work(wf),
        "changes": changes,
    }


def _outbound_cards(
    project: NotebookProject, source: NotebookProject, owner: Path, project_id: str, all_projects: bool
) -> list[DecisionCard]:
    del source, all_projects
    try:
        listing = outbound_gate.list_outbound(project, owner)
    except OutboundGateError:
        return []
    out: list[DecisionCard] = []
    for rec in listing.get("previews", ()):
        if rec.get("status") != "pending":
            continue
        preview_id = str(rec["preview_id"])
        sha = str(rec["payload_sha256"])
        provider = str(rec["provider"])
        model = str(rec["model"])
        purpose = str(rec["purpose"])
        redactions = len(rec.get("findings") or ())
        facts = (
            CardFact("Provider", provider),
            CardFact("Model", model),
            CardFact("Purpose", purpose),
            CardFact("Redactions", str(redactions)),
            CardFact("Digest", sha),
        )
        out.append(
            DecisionCard(
                id=f"outbound:{preview_id}",
                kind=CardKind.OUTBOUND_GATE,
                severity=CardSeverity.CRITICAL,
                title=f"Outbound send · {provider}/{model}",
                subject=purpose,
                status_label="Outbound gate",
                summary_facts=facts,
                diff_preview=str(rec.get("byte_diff") or ""),
                target=CardTarget("access", {"reveal": "local_store", "preview_id": preview_id}),
                actions=(
                    CardAction(
                        "deny",
                        "Deny send",
                        CardActionStyle.DANGER.value,
                        "local_store/deny_outbound",
                        {"preview_id": preview_id},
                        requires_digest=sha,
                    ),
                ),
                target_digest=sha,
                created_at=str(rec.get("created_at") or ""),
                project_id=project_id,
            )
        )
    return out


def _resolve_outbound_card(
    project: NotebookProject,
    source: NotebookProject,
    owner: Path,
    card: DecisionCard,
    action: CardAction,
    params: Mapping[str, Any],
) -> Mapping[str, Any] | None:
    project_id = project.read().project_id
    if card.kind is not CardKind.OUTBOUND_GATE:
        return None
    preview_id = str(action.rpc_params.get("preview_id") or "")
    author = outbound_gate.OWNER
    rationale = str(params.get("rationale") or "")
    try:
        if action.id == "deny":
            res = outbound_gate.deny_outbound(
                owner,
                preview_id=preview_id,
                reviewer=author,
                reason=rationale,
                project_id=project_id,
            )
            return {"outcome": "denied", **res}
    except OutboundGateError as exc:
        raise DecisionCardError("card_action_failed", str(exc)) from exc
    return None


def register_builtin_providers() -> None:
    """Register built-in Workflow DAG and Outbound Gate Decision Card providers idempotently."""
    global _REGISTERED
    if _REGISTERED and "workflow_gates" in cards_mod.registered_providers():
        return
    register_provider("workflow_gates", _workflow_cards, resolver=_resolve_workflow_card)
    register_provider("outbound_gate", _outbound_cards, resolver=_resolve_outbound_card)
    _REGISTERED = True
