"""River-Pilot attention-oriented inbox aggregation and queue controls (§4.1)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from . import notebook_access as access
from . import notebook_chautauqua as chautauqua
from . import notebook_decision_cards as decision_cards
from . import notebook_decision_cards_bridge as decision_cards_bridge
from . import notebook_jobs as jobs
from . import notebook_review as review
from . import notebook_threads as threads
from . import notebook_workspace as workspace
from .limits import LIMITS
from .notebook_project import NotebookProject

__all__ = (
    "PRIORITY_ORDER",
    "AttentionBucket",
    "AttentionItem",
    "AttentionKind",
    "build_summary",
    "handle",
)

_MAX_RECENT_DONE = LIMITS.notebook_attention_max_recent_done
_MAX_TITLE_CHARS = LIMITS.notebook_attention_max_title_chars


class AttentionBucket(StrEnum):
    NEEDS_YOU = "needs_you"
    RUNNING = "running"
    QUEUED = "queued"
    RECENT_DONE = "recent_done"


class AttentionKind(StrEnum):
    PENDING_PROPOSAL = "pending_proposal"
    NEEDS_APPROVAL = "needs_approval"
    ERRORED = "errored"
    RUNNING = "running"
    QUEUED = "queued"
    RECENT_DONE = "recent_done"


PRIORITY_ORDER: dict[AttentionKind, int] = {
    AttentionKind.PENDING_PROPOSAL: 0,
    AttentionKind.NEEDS_APPROVAL: 1,
    AttentionKind.ERRORED: 2,
    AttentionKind.RUNNING: 3,
    AttentionKind.QUEUED: 4,
    AttentionKind.RECENT_DONE: 5,
}


@dataclass(frozen=True, slots=True)
class AttentionItem:
    id: str
    bucket: AttentionBucket
    kind: AttentionKind
    priority: int
    title: str
    status_label: str
    tone: str
    project_id: str
    target_panel: str
    target_patch: dict[str, Any]
    thread_id: str | None = None
    turn_id: str | None = None
    proposal_id: str | None = None
    can_cancel: bool = False
    paused: bool = False
    sort_order: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "bucket": self.bucket.value, "kind": self.kind.value,
            "priority": self.priority, "title": self.title, "status_label": self.status_label,
            "tone": self.tone, "project_id": self.project_id, "target_panel": self.target_panel,
            "target_patch": dict(self.target_patch), "thread_id": self.thread_id,
            "turn_id": self.turn_id, "proposal_id": self.proposal_id,
            "can_cancel": self.can_cancel, "paused": self.paused,
        }


def _clip(text: str, maximum: int = _MAX_TITLE_CHARS) -> str:
    clean = " ".join(str(text or "").split())
    return clean if len(clean) <= maximum else clean[: maximum - 1] + "…"


def _boolean(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"invalid_{name}")
    return value


def _optional_str(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > 128:
        raise ValueError(f"invalid_{name}")
    return value


def _job_panel(kind: str) -> str:
    return {
        "Python cell": "experiment",
        "Python cells": "experiment",
        "Lean check": "theory",
        "TeX build": "paper",
    }.get(kind, "inbox")


def _block_excerpt(project: NotebookProject, block_id: str) -> str:
    for page in project.read().pages:
        for block in page.blocks:
            if block.id == block_id:
                return _clip(block.text, 96)
    return "Notebook block"


def _collect_needs_you(
    project: NotebookProject, source: NotebookProject, owner: Path, project_id: str, all_projects: bool
) -> tuple[list[AttentionItem], dict[str, int]]:
    items: list[AttentionItem] = []
    seq = 0

    edits, elsewhere_edits = review.ReviewStore(source, owner).pending(all_projects=all_projects)
    elsewhere_edits.pop(project_id, None)
    for edit in edits:
        seq += 1
        proposal_id = str(edit["proposal_id"])
        pending_n = int(edit.get("pending_count", 1))
        kind_raw = edit.get("kind")
        title = (
            _clip(str(edit.get("target") or "File edit"))
            if kind_raw == "file"
            else "Notebook promotion"
            if kind_raw == "promote"
            else _block_excerpt(project, str(edit.get("target") or ""))
        )
        prefix = "Interrupted edit" if edit.get("interrupted") else "Proposed edit"
        items.append(
            AttentionItem(
                id=f"proposal:{proposal_id}", bucket=AttentionBucket.NEEDS_YOU,
                kind=AttentionKind.PENDING_PROPOSAL,
                priority=PRIORITY_ORDER[AttentionKind.PENDING_PROPOSAL],
                title=title, status_label=f"{prefix} · {pending_n}" if pending_n > 1 else prefix,
                tone="warn", project_id=project_id, target_panel="review",
                target_patch={"proposal_id": proposal_id, "promotion": None},
                proposal_id=proposal_id, sort_order=seq,
            )
        )

    inbox = threads.handle(project, owner, "inbox", {"all_projects": all_projects})
    for decision in inbox.get("decisions", []):
        seq += 1
        citations = decision.get("citations") or []
        linked = citations[0].get("proposal_id") if citations and isinstance(citations[0], dict) else None
        panel = "review" if linked else "ask"
        patch = (
            {"proposal_id": linked, "promotion": None}
            if linked
            else {"thread_id": decision["thread_id"], "focusTurn": decision["turn_id"]}
        )
        items.append(
            AttentionItem(
                id=f"decision:{decision['id']}", bucket=AttentionBucket.NEEDS_YOU,
                kind=AttentionKind.NEEDS_APPROVAL,
                priority=PRIORITY_ORDER[AttentionKind.NEEDS_APPROVAL],
                title=_clip(decision.get("description") or decision.get("thread_title") or "Decision"),
                status_label="Approval", tone="warn", project_id=str(decision["project_id"]),
                target_panel=panel, target_patch=patch,
                thread_id=str(decision["thread_id"]), turn_id=str(decision["turn_id"]),
                proposal_id=str(linked) if linked else None, sort_order=seq,
            )
        )

    delegated = access.handle(source, owner, "review/list", {})
    for entry in delegated.get("reviews", []):
        if entry.get("decision") != "pending":
            continue
        seq += 1
        payload = entry.get("payload") or {}
        is_scratch = entry.get("kind") == "complete"
        patch = (
            {"tab": "scratch", "scratchID": payload.get("target")}
            if is_scratch
            else {"tab": "inbox", "offset": 0}
        )
        items.append(
            AttentionItem(
                id=f"access:{entry['event_id']}", bucket=AttentionBucket.NEEDS_YOU,
                kind=AttentionKind.NEEDS_APPROVAL,
                priority=PRIORITY_ORDER[AttentionKind.NEEDS_APPROVAL],
                title=_clip(payload.get("text") or str(entry.get("agent_id") or "Agent review")),
                status_label="Scratchpad" if is_scratch else "Approval", tone="warn",
                project_id=project_id, target_panel="access", target_patch=patch, sort_order=seq,
            )
        )
    for drifted in chautauqua.drifted_locks(source, owner):
        seq += 1
        items.append(
            AttentionItem(
                id=f"chautauqua:{drifted['lock_id']}", bucket=AttentionBucket.NEEDS_YOU,
                kind=AttentionKind.NEEDS_APPROVAL,
                priority=PRIORITY_ORDER[AttentionKind.NEEDS_APPROVAL],
                title=_clip(f"Statement drifted · {drifted['name']}"),
                status_label="Chautauqua Lite", tone="bad", project_id=project_id,
                target_panel="theory",
                target_patch={"file": drifted["file"], "name": drifted["name"], "reveal": "chautauqua"},
                sort_order=seq,
            )
        )
    return items, elsewhere_edits


def _collect_turn_items(
    project: NotebookProject, owner: Path, project_id: str, all_projects: bool
) -> list[AttentionItem]:
    items: list[AttentionItem] = []
    with threads._database(owner, project) as db:
        sql = """SELECT turn.id, turn.thread_id, turn.state, turn.mode, turn.instruction,
                        turn.error, thread.title AS thread_title, thread.project_id,
                        thread.manual_pause, thread.pause_id, turn.rowid AS seq_no
                   FROM turn JOIN thread ON thread.id = turn.thread_id"""
        if all_projects:
            turn_rows = db.execute(sql + " ORDER BY turn.rowid DESC LIMIT 512").fetchall()
        else:
            turn_rows = db.execute(
                sql + " WHERE thread.project_id = ? ORDER BY turn.rowid DESC LIMIT 512",
                (project_id,),
            ).fetchall()

    recent_done_count = 0
    for row in turn_rows:
        t_state, t_id, turn_id = str(row["state"]), str(row["thread_id"]), str(row["id"])
        t_proj = str(row["project_id"])
        paused = bool(row["manual_pause"] or row["pause_id"])
        title = _clip(row["thread_title"] or row["instruction"] or "Thread")
        patch = {"thread_id": t_id, "focusTurn": turn_id, "follow": False}
        seq_no = int(row["seq_no"])

        if t_state == "failed":
            err = str(row["error"] or "").replace("_", " ").strip()
            items.append(
                AttentionItem(
                    id=f"error:{turn_id}", bucket=AttentionBucket.NEEDS_YOU,
                    kind=AttentionKind.ERRORED, priority=PRIORITY_ORDER[AttentionKind.ERRORED],
                    title=title, status_label=_clip(f"Failed · {err}" if err else "Failed", 48),
                    tone="bad", project_id=t_proj, target_panel="ask", target_patch=patch,
                    thread_id=t_id, turn_id=turn_id, sort_order=-seq_no,
                )
            )
        elif t_state in ("claimed", "delivered"):
            items.append(
                AttentionItem(
                    id=f"running:{turn_id}", bucket=AttentionBucket.RUNNING,
                    kind=AttentionKind.RUNNING, priority=PRIORITY_ORDER[AttentionKind.RUNNING],
                    title=title, status_label="Steer" if row["mode"] == "steer" else "Running",
                    tone="good", project_id=t_proj, target_panel="ask", target_patch=patch,
                    thread_id=t_id, turn_id=turn_id, sort_order=-seq_no,
                )
            )
        elif t_state == "queued":
            items.append(
                AttentionItem(
                    id=f"queued:{turn_id}", bucket=AttentionBucket.QUEUED,
                    kind=AttentionKind.QUEUED, priority=PRIORITY_ORDER[AttentionKind.QUEUED],
                    title=_clip(row["instruction"] or title),
                    status_label="Paused" if paused else "Queued",
                    tone="warn" if paused else "muted", project_id=t_proj,
                    target_panel="ask", target_patch=patch, thread_id=t_id, turn_id=turn_id,
                    can_cancel=t_proj == project_id, paused=paused, sort_order=seq_no,
                )
            )
        elif t_state == "completed" and recent_done_count < _MAX_RECENT_DONE:
            recent_done_count += 1
            items.append(
                AttentionItem(
                    id=f"done:{turn_id}", bucket=AttentionBucket.RECENT_DONE,
                    kind=AttentionKind.RECENT_DONE,
                    priority=PRIORITY_ORDER[AttentionKind.RECENT_DONE],
                    title=title, status_label="Done", tone="good", project_id=t_proj,
                    target_panel="ask", target_patch=patch, thread_id=t_id, turn_id=turn_id,
                    sort_order=-seq_no,
                )
            )
    return items


def build_summary(
    project: NotebookProject, owner: Path, *, all_projects: bool = False
) -> dict[str, Any]:
    """Aggregate proposals, approvals, errors, active runs, queued turns, and recent completions."""
    project_id = project.read().project_id
    source = workspace.source_project(project, owner)

    items, elsewhere_edits = _collect_needs_you(project, source, owner, project_id, all_projects)
    items.extend(_collect_turn_items(project, owner, project_id, all_projects))

    active_jobs, jobs_incomplete = jobs.active(owner, None if all_projects else project_id)
    for idx, job in enumerate(active_jobs):
        kind_label = str(job.get("kind") or "Local job")
        items.append(
            AttentionItem(
                id=f"job:{job['project_id']}:{kind_label}:{idx}",
                bucket=AttentionBucket.RUNNING, kind=AttentionKind.RUNNING,
                priority=PRIORITY_ORDER[AttentionKind.RUNNING],
                title=kind_label, status_label="Running", tone="good",
                project_id=str(job["project_id"]), target_panel=_job_panel(kind_label),
                target_patch={}, sort_order=idx,
            )
        )

    # Deterministic priority sort: pending_proposal > needs_approval > errored > running > queued > recent_done
    items.sort(key=lambda item: (item.priority, item.sort_order, item.id))

    by_bucket: dict[str, list[dict[str, Any]]] = {bucket.value: [] for bucket in AttentionBucket}
    for item in items:
        by_bucket[item.bucket.value].append(item.to_dict())

    needs_ids = [item.id for item in items if item.bucket is AttentionBucket.NEEDS_YOU]
    decision_cards_bridge.register_builtin_providers()
    cards = decision_cards.build_cards(
        project, owner, all_projects=all_projects, order_ids=needs_ids
    )

    paused_groups = threads.handle(project, owner, "paused_groups", {}).get("groups", [])
    needs_n = len(by_bucket[AttentionBucket.NEEDS_YOU.value])
    run_n = len(by_bucket[AttentionBucket.RUNNING.value])
    queued_n = len(by_bucket[AttentionBucket.QUEUED.value])
    counts = {
        "needs_you": needs_n, "running": run_n, "queued": queued_n,
        "recent_done": len(by_bucket[AttentionBucket.RECENT_DONE.value]),
        "pending_proposals": sum(1 for i in items if i.kind is AttentionKind.PENDING_PROPOSAL),
        "needs_approval": sum(1 for i in items if i.kind is AttentionKind.NEEDS_APPROVAL),
        "errored": sum(1 for i in items if i.kind is AttentionKind.ERRORED),
        "unread": needs_n, "total_active": needs_n + run_n + queued_n,
    }
    return {
        "project_id": project_id, "all_projects": all_projects,
        "counts": counts, "buckets": by_bucket,
        "items": [item.to_dict() for item in items],
        "cards": [card.to_dict() for card in cards],
        "paused_groups": paused_groups,
        "queue_paused": bool(paused_groups)
        or any(i.paused for i in items if i.bucket is AttentionBucket.QUEUED),
        "jobs_incomplete": jobs_incomplete, "elsewhere_edits": elsewhere_edits,
    }


def _pause_queue(project: NotebookProject, owner: Path, params: dict[str, Any]) -> dict[str, Any]:
    all_projects = _boolean(params.get("all_projects", False), "all_projects")
    thread_id = _optional_str(params.get("thread_id"), "thread_id")
    if thread_id is not None:
        result = threads.handle(
            project, owner, "set_paused", {"thread_id": thread_id, "paused": True}
        )
        return {
            "pause_id": None, "thread_id": thread_id,
            "paused_threads": [result["thread"]["id"]], "already_paused": False,
            "summary": build_summary(project, owner, all_projects=all_projects),
        }

    preview = threads.handle(project, owner, "pause_preview", {"all_projects": all_projects})
    if not (preview.get("targets") or []):
        existing = threads.handle(project, owner, "paused_groups", {}).get("groups", [])
        return {
            "pause_id": existing[0]["pause_id"] if existing else None,
            "paused_threads": [], "already_paused": bool(existing),
            "summary": build_summary(project, owner, all_projects=all_projects),
        }
    applied = threads.handle(project, owner, "pause", {"preview_id": preview["preview_id"]})
    return {
        "pause_id": applied["pause_id"],
        "paused_threads": list(applied.get("paused", [])), "already_paused": False,
        "summary": build_summary(project, owner, all_projects=all_projects),
    }


def _resume_queue(project: NotebookProject, owner: Path, params: dict[str, Any]) -> dict[str, Any]:
    all_projects = _boolean(params.get("all_projects", False), "all_projects")
    thread_id = _optional_str(params.get("thread_id"), "thread_id")
    pause_id = _optional_str(params.get("pause_id"), "pause_id")

    if thread_id is not None:
        result = threads.handle(
            project, owner, "set_paused", {"thread_id": thread_id, "paused": False}
        )
        return {
            "resumed_groups": [], "resumed_threads": [result["thread"]["id"]],
            "preserved_threads": [],
            "summary": build_summary(project, owner, all_projects=all_projects),
        }

    if pause_id is not None:
        applied = threads.handle(project, owner, "resume", {"pause_id": pause_id})
        return {
            "resumed_groups": [pause_id],
            "resumed_threads": list(applied.get("resumed", [])),
            "preserved_threads": list(applied.get("preserved", [])),
            "summary": build_summary(project, owner, all_projects=all_projects),
        }

    groups = threads.handle(project, owner, "paused_groups", {}).get("groups", [])
    resumed_groups: list[str] = []
    resumed_threads: list[str] = []
    preserved_threads: list[str] = []
    for group in groups:
        gid = str(group["pause_id"])
        applied = threads.handle(project, owner, "resume", {"pause_id": gid})
        resumed_groups.append(gid)
        resumed_threads.extend(applied.get("resumed", []))
        preserved_threads.extend(applied.get("preserved", []))
    return {
        "resumed_groups": resumed_groups, "resumed_threads": resumed_threads,
        "preserved_threads": preserved_threads,
        "summary": build_summary(project, owner, all_projects=all_projects),
    }


def _cancel_queued(project: NotebookProject, owner: Path, params: dict[str, Any]) -> dict[str, Any]:
    all_projects = _boolean(params.get("all_projects", False), "all_projects")
    turn_id = _optional_str(params.get("turn_id"), "turn_id")
    if turn_id is None:
        raise ValueError("missing_turn_id")
    project_id = project.read().project_id
    with threads._database(owner, project) as db:
        row = db.execute(
            """SELECT turn.id, turn.state FROM turn
                 JOIN thread ON thread.id = turn.thread_id
                WHERE turn.id = ? AND thread.project_id = ?""",
            (turn_id, project_id),
        ).fetchone()
    if row is None:
        raise threads.ThreadError("missing_turn", "turn unavailable in this project")
    if row["state"] == "canceled":
        return {
            "turn_id": turn_id, "state": "canceled", "already_canceled": True,
            "summary": build_summary(project, owner, all_projects=all_projects),
        }
    result = threads.handle(project, owner, "cancel", {"turn_id": turn_id})
    return {
        "turn_id": result["turn"]["id"], "state": result["turn"]["state"],
        "already_canceled": False,
        "summary": build_summary(project, owner, all_projects=all_projects),
    }


def handle(
    project: NotebookProject, owner: Path, action: str, params: dict[str, Any]
) -> dict[str, Any]:
    """Handle `attention/*` Studio RPC actions."""
    decision_cards_bridge.register_builtin_providers()
    if not isinstance(params, dict):
        raise TypeError("invalid_params")
    if action in {"summary", "activity", "list"}:
        return build_summary(
            project, owner, all_projects=_boolean(params.get("all_projects", False), "all_projects")
        )
    if action == "cards":
        all_projects = _boolean(params.get("all_projects", False), "all_projects")
        cards = decision_cards.build_cards(project, owner, all_projects=all_projects)
        return {
            "project_id": project.read().project_id,
            "all_projects": all_projects,
            "cards": [card.to_dict() for card in cards],
        }
    if action == "resolve_card":
        all_projects = _boolean(params.get("all_projects", False), "all_projects")
        resolved = decision_cards.resolve_card(project, owner, params)
        summary = build_summary(project, owner, all_projects=all_projects)
        return {**resolved, "cards": summary["cards"], "summary": summary}
    if action == "pause_queue":
        return _pause_queue(project, owner, params)
    if action == "resume_queue":
        return _resume_queue(project, owner, params)
    if action == "cancel_queued":
        return _cancel_queued(project, owner, params)
    raise ValueError("unsupported_attention_action")
