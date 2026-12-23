"""O(N) block-to-thread anchor index for Notebook inline agent discussions (§6.2)."""

from __future__ import annotations

import json
from enum import StrEnum
from pathlib import Path
from typing import Any

from . import notebook_threads as threads
from .limits import LIMITS
from .notebook_limited import cut_text
from .notebook_project import NotebookProject, Page, ProjectSnapshot
from .notebook_review import ReviewStore
from .notebook_steering import JOINED

__all__ = (
    "InlineStatus",
    "InlineThreadError",
    "block_threads_for_page",
    "inline_tasks",
)

_MAX_TURN_SCAN = LIMITS.notebook_inline_threads_max_turn_scan
_GRANULAR_STATES = {
    "claimed": "Working",
    "delivered": "Working",
    "queued": "Waiting",
    "completed": "Answered",
    "canceled": "Canceled",
    "failed": "Failed",
}


class InlineThreadError(ValueError):
    """Typed refusal for inline block-thread anchor queries."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


class InlineStatus(StrEnum):
    """Canonical §6.2 status badge for inline block-anchored discussions."""

    RUNNING = "Running"
    PAUSED = "Paused"
    NEEDS_REVIEW = "Needs review"
    FAILED = "Failed"
    CANCELED = "Cancelled"
    DONE = "Done"


def _status(turn_state: str, *, error: str | None, paused: bool) -> InlineStatus:
    """What a turn that waits for no review says. Only a queued message is held by a pause."""
    if turn_state in threads._ACTIVE:
        return InlineStatus.RUNNING
    if turn_state == "queued":
        return InlineStatus.PAUSED if paused else InlineStatus.RUNNING
    if turn_state == "canceled" or error == "cancelled":
        return InlineStatus.CANCELED
    return InlineStatus.FAILED if turn_state == "failed" else InlineStatus.DONE


def _pending_proposals(project: NotebookProject, owner: Path) -> tuple[set[str], dict[str, str]]:
    edits, _ = ReviewStore(project, owner).pending(all_projects=False)
    active_ids = {item["proposal_id"] for item in edits}
    by_block: dict[str, str] = {}
    for item in edits:
        if item.get("kind") == "block" and isinstance(item.get("target"), str):
            by_block[item["target"]] = item["proposal_id"]
    return active_ids, by_block


def _extract_citation_meta(
    raw_citations: str | None, active_proposals: set[str]
) -> tuple[str | None, list[dict[str, Any]], int]:
    if not raw_citations:
        return None, [], 0
    citations = json.loads(raw_citations)
    if not isinstance(citations, list) or not citations:
        return None, [], 0
    first = citations[0] if isinstance(citations[0], dict) else {}
    proposal_id = first.get("proposal_id")
    if not isinstance(proposal_id, str) or proposal_id not in active_proposals:
        proposal_id = None
    provenance = first.get("context_provenance")
    if not isinstance(provenance, list):
        provenance = []
    ref_count = len(provenance) if provenance else len(citations)
    return proposal_id, provenance, ref_count


def _collect_block_threads(
    project: NotebookProject, owner: Path, *, page_id: str | None = None
) -> tuple[ProjectSnapshot, Page | None, dict[str, list[dict[str, Any]]], list[str]]:
    """Build an O(N) block-to-thread anchor index directly from durable SQLite thread records."""
    snapshot = project.read()
    target_page: Page | None = None
    if page_id is not None:
        if not isinstance(page_id, str) or not page_id.strip():
            raise InlineThreadError("invalid_page_id", "page_id must be a non-empty string")
        target_page = next((page for page in snapshot.pages if page.id == page_id), None)
        if target_page is None:
            raise InlineThreadError("missing_page", "page unavailable in project")
        ordered_blocks = [block.id for block in target_page.blocks]
    else:
        ordered_blocks = [block.id for page in snapshot.pages for block in page.blocks]
    allowed_blocks = set(ordered_blocks)
    if not allowed_blocks:
        return snapshot, target_page, {}, ordered_blocks

    active_proposals, proposal_by_block = _pending_proposals(project, owner)

    with threads._database(owner, project) as db:
        thread_rows = db.execute(
            """SELECT id, title, analyst, manual_pause, pause_id, parent_id,
                      parent_turn_id, fork_selection, base_revision, rowid AS thread_seq
                 FROM thread
                WHERE project_id=?
                ORDER BY rowid DESC""",
            (snapshot.project_id,),
        ).fetchall()
        turn_rows = db.execute(
            """SELECT r.id AS turn_id, r.thread_id, substr(r.instruction, 1, 160) AS instruction,
                      substr(r.answer, 1, 240) AS answer, r.state, r.error, r.revision,
                      r.selection, r.citations, r.rowid AS turn_seq, d.state AS decision,
                      c.started AS started_at
                 FROM turn AS r
                 JOIN thread AS t ON t.id=r.thread_id
                 LEFT JOIN decision AS d ON d.turn_id=r.id
                 LEFT JOIN turn_clock AS c ON c.turn_id=r.id
                WHERE t.project_id=?
                ORDER BY r.rowid DESC
                LIMIT ?""",
            (snapshot.project_id, _MAX_TURN_SCAN),
        ).fetchall()

    threads_by_id = {row["id"]: row for row in thread_rows}
    turn_counts: dict[str, int] = {}
    pending_by_block: dict[str, int] = {}
    best_by_pair: dict[tuple[str, str], tuple[tuple[int, int, int], dict[str, Any]]] = {}

    for row in turn_rows:
        tid = row["thread_id"]
        turn_counts[tid] = turn_counts.get(tid, 0) + 1
        if row["state"] == JOINED:
            continue  # Part of the answer it reached. The question of that answer is the anchor.
        raw_sel = row["selection"]
        if not raw_sel:
            continue
        sel = json.loads(raw_sel)
        if not isinstance(sel, dict) or sel.get("kind") != "block":
            continue
        block_id = sel.get("target_id")
        if block_id not in allowed_blocks:
            continue
        has_decision = row["decision"] == "pending"
        if has_decision:
            pending_by_block[block_id] = pending_by_block.get(block_id, 0) + 1

        proposal_id, provenance, ref_count = _extract_citation_meta(
            row["citations"], active_proposals
        )
        turn_state = row["state"]
        has_proposal = proposal_id is not None
        priority = (
            0
            if (has_decision or has_proposal)
            else (1 if turn_state in ("delivered", "claimed", "queued") else 2)
        )
        rank = (priority, -int(row["turn_seq"]), -int(threads_by_id[tid]["thread_seq"]))
        pair = (block_id, tid)
        existing = best_by_pair.get(pair)
        if existing is not None and existing[0] <= rank:
            continue

        trow = threads_by_id[tid]
        granular = _GRANULAR_STATES[turn_state]
        if has_decision:
            granular = "Needs review"
        elif granular == "Waiting" and (trow["manual_pause"] or trow["pause_id"]):
            granular = "Paused"

        if has_decision or has_proposal:
            badge = InlineStatus.NEEDS_REVIEW
        else:
            badge = _status(turn_state, error=row["error"], paused=bool(trow["manual_pause"] or trow["pause_id"]))

        answer = row["answer"]
        instruction = row["instruction"]
        best_by_pair[pair] = (
            rank,
            {
                "block_id": block_id,
                "thread_id": tid,
                "turn_id": row["turn_id"],
                "title": trow["title"],
                "analyst": trow["analyst"] or "Analyst",
                "status": str(badge),
                "state": granular,
                "started_at": row["started_at"] if turn_state in threads._ACTIVE else None,
                "instruction": instruction,
                "answer": answer,
                "summary": answer or instruction,
                "proposal_id": proposal_id,
                "reference_count": ref_count,
                "parent_id": trow["parent_id"],
                "revision": row["revision"],
                "context_provenance": provenance,
            },
        )

    # Also anchor threads forked directly from a block selection before their first turn.
    for trow in thread_rows:
        raw_fork = trow["fork_selection"]
        if not raw_fork:
            continue
        sel = json.loads(raw_fork)
        if not isinstance(sel, dict) or sel.get("kind") != "block":
            continue
        block_id = sel.get("target_id")
        if block_id not in allowed_blocks:
            continue
        tid = trow["id"]
        pair = (block_id, tid)
        if pair in best_by_pair:
            continue
        excerpt = cut_text(str(sel.get("excerpt") or ""), LIMITS.notebook_row_chars)
        proposal_id = proposal_by_block.get(block_id)
        paused = bool(trow["manual_pause"] or trow["pause_id"])
        badge = (InlineStatus.NEEDS_REVIEW if proposal_id
                 else InlineStatus.PAUSED if paused else InlineStatus.DONE)
        rank = (3, 0, -int(trow["thread_seq"]))
        best_by_pair[pair] = (
            rank,
            {
                "block_id": block_id,
                "thread_id": tid,
                "turn_id": trow["parent_turn_id"] or "",
                "title": trow["title"],
                "analyst": trow["analyst"] or "Analyst",
                "status": str(badge),
                "state": "Paused" if paused else "Ready",
                "started_at": None,
                "instruction": excerpt,
                "answer": None,
                "summary": excerpt,
                "proposal_id": proposal_id,
                "reference_count": 1 if excerpt else 0,
                "parent_id": trow["parent_id"],
                "revision": trow["base_revision"],
                "context_provenance": [],
            },
        )

    grouped: dict[str, list[tuple[tuple[int, int, int], dict[str, Any]]]] = {}
    for (block_id, _tid), ranked in best_by_pair.items():
        grouped.setdefault(block_id, []).append(ranked)

    by_block: dict[str, list[dict[str, Any]]] = {}
    for block_id in ordered_blocks:
        entries = grouped.get(block_id)
        if not entries:
            continue
        entries.sort(key=lambda item: item[0])
        block_pending = pending_by_block.get(block_id, 0)
        fallback_proposal = proposal_by_block.get(block_id)
        thread_count = len(entries)
        enriched: list[dict[str, Any]] = []
        for _rank, rec in entries:
            prop_id = rec["proposal_id"] or fallback_proposal
            status = (
                str(InlineStatus.NEEDS_REVIEW)
                if prop_id is not None or rec["status"] == str(InlineStatus.NEEDS_REVIEW)
                else rec["status"]
            )
            enriched.append(
                {
                    **rec,
                    "status": status,
                    "proposal_id": prop_id,
                    "pending": block_pending,
                    "thread_count": thread_count,
                    "turn_count": turn_counts.get(rec["thread_id"], 0),
                }
            )
        by_block[block_id] = enriched
    return snapshot, target_page, by_block, ordered_blocks


def block_threads_for_page(project: NotebookProject, owner: Path, page_id: str) -> dict[str, Any]:
    """Return an O(N) block-to-thread anchor index for a page backed by durable threads."""
    snapshot, page, by_block, ordered_blocks = _collect_block_threads(
        project, owner, page_id=page_id
    )
    assert page is not None
    anchors = [by_block[bid][0] for bid in ordered_blocks if bid in by_block]
    return {
        "project_id": snapshot.project_id,
        "page_id": page.id,
        "revision": snapshot.revision,
        "blocks": by_block,
        "anchors": anchors,
        "total_threads": sum(len(items) for items in by_block.values()),
    }


def inline_tasks(project: NotebookProject, owner: Path) -> list[dict[str, Any]]:
    """Return per-block inline discussion cards for Notebook mode (`project/activity`)."""
    _snapshot, _page, by_block, ordered_blocks = _collect_block_threads(
        project, owner, page_id=None
    )
    cards: list[dict[str, Any]] = []
    for block_id in ordered_blocks:
        entries = by_block.get(block_id)
        if not entries:
            continue
        primary = entries[0]
        cards.append(
            {
                "blockID": primary["block_id"],
                "threadID": primary["thread_id"],
                "turnID": primary["turn_id"],
                "title": primary["title"],
                "analyst": primary["analyst"],
                "instruction": primary["instruction"],
                "answer": primary["answer"],
                "pending": primary["pending"],
                "state": primary["state"],
                "startedAt": primary["started_at"],
                "badge": primary["status"],
                "proposalID": primary["proposal_id"],
                "referenceCount": primary["reference_count"],
                "threadCount": primary["thread_count"],
                "turnCount": primary["turn_count"],
            }
        )
    return cards
