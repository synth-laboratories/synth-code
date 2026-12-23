"""Read-only per-block inline discussion summaries backed by durable threads and reviews (§6.2)."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import notebook_review as review
from .limits import LIMITS
from .notebook_project import NotebookProject, Page, ProjectSnapshot

__all__ = ("OutlineDiscussionError", "block_discussions", "handle")

_MAX_BLOCK_IDS, _MAX_LIMIT_PER_BLOCK, _DEFAULT_LIMIT_PER_BLOCK = 512, 20, 8
_MAX_EXCERPT_CHARS, _MAX_TURN_SCAN, _MAX_REVIEW_RECORDS = 220, 4096, 4096
_ALLOWED_PARAMS = frozenset({"page_id", "block_ids", "limit_per_block"})
_PENDING_REVIEW_STATES = frozenset({"pending", "applying", "undoing"})
_STATUS_PRIORITY = {"needs_you": 0, "running": 1, "queued": 2, "idle": 3}


class OutlineDiscussionError(ValueError):
    """Typed refusal for outline inline discussion queries."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


def _format_utc(mtime_ns: int) -> str:
    stamp = datetime.fromtimestamp(mtime_ns / 1_000_000_000, tz=UTC).replace(microsecond=0)
    return stamp.isoformat().replace("+00:00", "Z")


def _truncate_excerpt(raw: str | None) -> str:
    if not isinstance(raw, str) or not raw:
        return ""
    collapsed = " ".join(raw.split())
    return collapsed if len(collapsed) <= _MAX_EXCERPT_CHARS else collapsed[: _MAX_EXCERPT_CHARS - 1].rstrip() + "…"


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\x00" not in value and len(value) <= 128


def _validate_owner(project: NotebookProject, owner: Path) -> None:
    if not owner.is_absolute() or owner.resolve() != owner:
        raise OutlineDiscussionError("unsafe_owner", "absolute private directory required")
    roots = [project.root.resolve()]
    if isinstance(nb_root := getattr(project, "notebook_root", None), Path):
        roots.append(nb_root.resolve())
    if any(owner == r or owner.is_relative_to(r) or r.is_relative_to(owner) for r in roots):
        raise OutlineDiscussionError("unsafe_owner", "owner state overlaps project")
    try:
        info = owner.lstat()
    except OSError as exc:
        raise OutlineDiscussionError("unsafe_owner", "owner directory unavailable") from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise OutlineDiscussionError("unsafe_owner", "owner directory permissions")


def _parse_targets(
    snapshot: ProjectSnapshot, params: dict[str, Any]
) -> tuple[Page | None, list[str], int]:
    if not isinstance(params, dict) or set(params) - _ALLOWED_PARAMS:
        raise OutlineDiscussionError("invalid_params", "invalid parameters")
    raw_page_id, raw_block_ids = params.get("page_id"), params.get("block_ids")
    limit = params.get("limit_per_block", _DEFAULT_LIMIT_PER_BLOCK)
    if type(limit) is not int or not 1 <= limit <= _MAX_LIMIT_PER_BLOCK:
        raise OutlineDiscussionError("invalid_limit", "limit_per_block out of range")
    if raw_page_id is None and raw_block_ids is None:
        raise OutlineDiscussionError("invalid_params", "page_id or block_ids required")

    target_page: Page | None = None
    if raw_page_id is not None:
        if not _valid_id(raw_page_id):
            raise OutlineDiscussionError("invalid_page_id", "invalid page_id")
        target_page = next((p for p in snapshot.pages if p.id == raw_page_id), None)
        if target_page is None:
            raise OutlineDiscussionError("missing_page", "page unavailable in project")

    project_blocks = (
        {b.id for b in target_page.blocks}
        if target_page is not None
        else {b.id for p in snapshot.pages for b in p.blocks}
    )
    if raw_block_ids is not None:
        if not isinstance(raw_block_ids, list) or not 1 <= len(raw_block_ids) <= _MAX_BLOCK_IDS:
            raise OutlineDiscussionError("invalid_block_ids", "bounded non-empty block_ids required")
        ordered: list[str] = []
        seen: set[str] = set()
        for bid in raw_block_ids:
            if not _valid_id(bid):
                raise OutlineDiscussionError("invalid_block_ids", "invalid block_id entry")
            if bid not in project_blocks:
                raise OutlineDiscussionError("missing_block", "block unavailable in project")
            if bid not in seen:
                seen.add(bid)
                ordered.append(bid)
        return target_page, ordered, limit
    assert target_page is not None
    return target_page, [b.id for b in target_page.blocks], limit


def _passive_pending_reviews(
    owner: Path, project_id: str, allowed: set[str]
) -> tuple[dict[str, int], dict[str, list[tuple[int, str]]]]:
    """Read pending review proposals strictly read-only without creating lock files."""
    pending_mtimes: dict[str, int] = {}
    block_proposals: dict[str, list[tuple[int, str]]] = {}
    try:
        with review._directory(owner) as dir_fd:
            meta = os.fstat(dir_fd)
            if meta.st_uid != os.getuid() or stat.S_IMODE(meta.st_mode) != 0o700:
                raise OutlineDiscussionError("unsafe_owner", "owner directory must be private 0700")
            with os.scandir(dir_fd) as entries:
                for count, entry in enumerate(entries, start=1):
                    if count > _MAX_REVIEW_RECORDS:
                        raise OutlineDiscussionError("review_limit_exceeded", "too many review records")
                    if not (entry.name.startswith("review-") and entry.name.endswith(".json")):
                        continue
                    st = os.lstat(entry.name, dir_fd=dir_fd)
                    record = review._load(dir_fd, entry.name)
                    if record["project_id"] != project_id:
                        continue
                    groups = [g for g in record["groups"] if g["state"] in _PENDING_REVIEW_STATES]
                    if not groups:
                        continue
                    pid = record["id"]
                    pending_mtimes[pid] = st.st_mtime_ns
                    targets = {
                        e["target"]
                        for g in groups
                        for e in g["edits"]
                        if e["kind"] == "block" and e["target"] in allowed
                    } | {cid for g in groups for cid in (g.get("affected_claims") or ()) if cid in allowed}
                    for bid in targets:
                        block_proposals.setdefault(bid, []).append((st.st_mtime_ns, pid))
    except review.ReviewError as exc:
        raise OutlineDiscussionError(str(exc.code), exc.detail) from exc
    except OSError as exc:
        raise OutlineDiscussionError("owner_store_error", "review store unavailable") from exc
    for items in block_proposals.values():
        items.sort(key=lambda pair: (-pair[0], pair[1]))
    return pending_mtimes, block_proposals


def _passive_thread_rows(
    owner: Path, project_id: str
) -> tuple[int, list[sqlite3.Row], list[sqlite3.Row]] | None:
    """Open the durable thread SQLite store strictly read-only; return None if absent."""
    db_path = owner / "notebook-threads.sqlite3"
    def _ok(st: os.stat_result) -> bool:
        return stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not (st.st_mode & 0o077) and st.st_nlink == 1
    try:
        fd = os.open(db_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise OutlineDiscussionError("unsafe_owner", "thread store unavailable") from exc
    try:
        info = os.fstat(fd)
        if not _ok(info):
            raise OutlineDiscussionError("unsafe_owner", "database permissions")
        db = sqlite3.connect(f"file:{quote(str(db_path), safe='/')}?mode=ro", uri=True, timeout=LIMITS.notebook_database_wait_seconds)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA query_only = ON")
            after = os.lstat(db_path)
            if not _ok(after) or (after.st_dev, after.st_ino) != (info.st_dev, info.st_ino):
                raise OutlineDiscussionError("unsafe_owner", "database changed")
            thread_rows = db.execute(
                "SELECT id, title, manual_pause, pause_id, parent_id, parent_turn_id, "
                "fork_selection, rowid AS thread_seq FROM thread WHERE project_id=? ORDER BY rowid DESC",
                (project_id,),
            ).fetchall()
            turn_rows = db.execute(
                "SELECT r.id AS turn_id, r.thread_id, r.answer, r.state, r.selection, "
                "r.citations, r.rowid AS turn_seq, d.state AS decision "
                "FROM turn AS r JOIN thread AS t ON t.id=r.thread_id "
                "LEFT JOIN decision AS d ON d.turn_id=r.id "
                "WHERE t.project_id=? ORDER BY r.rowid DESC LIMIT ?",
                (project_id, _MAX_TURN_SCAN),
            ).fetchall()
        finally:
            db.close()
    except OSError as exc:
        raise OutlineDiscussionError("unsafe_owner", "thread store unavailable") from exc
    except sqlite3.Error as exc:
        raise OutlineDiscussionError("owner_store_error", "thread store unavailable") from exc
    finally:
        os.close(fd)
    return info.st_mtime_ns, thread_rows, turn_rows


def _block_anchor(raw: str | None, allowed: set[str]) -> str | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if isinstance(parsed, dict) and parsed.get("kind") == "block":
        bid = parsed.get("target_id")
        if isinstance(bid, str) and bid in allowed:
            return bid
    return None


def _collect_citations(
    raw: str | None, pending_mtimes: dict[str, int], refs: set[str], proposals: list[str]
) -> str | None:
    if not raw:
        return None
    try:
        items = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(items, list):
        return None
    found_ts: str | None = None
    for item in items:
        if isinstance(item, str) and item.strip():
            refs.add("str:" + item.strip())
        elif isinstance(item, dict):
            if found_ts is None:
                for key in ("updated_at", "completed_at", "timestamp"):
                    if isinstance(val := item.get(key), str) and val.strip():
                        found_ts = val.strip()
                        break
            if isinstance(pid := item.get("proposal_id"), str) and pid in pending_mtimes and pid not in proposals:
                proposals.append(pid)
            if isinstance(prov := item.get("context_provenance"), list) and prov:
                for entry in prov:
                    key = entry["id"] if isinstance(entry, dict) and isinstance(entry.get("id"), str) else json.dumps(entry, sort_keys=True, separators=(",", ":"))
                    refs.add("prov:" + key)
            elif item:
                refs.add("cit:" + json.dumps(item, sort_keys=True, separators=(",", ":")))
    return found_ts


def _reply(snapshot: ProjectSnapshot, page: Page | None, discussions: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    return {
        "project_id": snapshot.project_id, "page_id": page.id if page is not None else None,
        "revision": snapshot.revision, "discussions": discussions,
        "total_threads": sum(len(v) for v in discussions.values()), "total_blocks": len(discussions),
    }


def block_discussions(
    project: NotebookProject, owner: Path, params: dict[str, Any]
) -> dict[str, Any]:
    """Return bounded, deterministic per-block inline discussion summaries."""
    _validate_owner(project, owner)
    snapshot = project.read()
    page, ordered_blocks, limit_per_block = _parse_targets(snapshot, params)
    allowed = set(ordered_blocks)
    if not allowed or (thread_data := _passive_thread_rows(owner, snapshot.project_id)) is None:
        return _reply(snapshot, page, {})

    db_mtime_ns, thread_rows, turn_rows = thread_data
    pending_mtimes, block_proposals = _passive_pending_reviews(owner, snapshot.project_id, allowed)
    threads_by_id = {row["id"]: row for row in thread_rows}
    stats: dict[str, dict[str, Any]] = {}
    anchored: dict[str, set[str]] = {}

    for row in turn_rows:
        tid = row["thread_id"]
        st = stats.setdefault(tid, {
            "turn_count": 0, "latest_turn_seq": int(row["turn_seq"]), "latest_turn_id": row["turn_id"],
            "latest_turn_state": row["state"], "latest_completed_turn_id": None, "latest_agent_excerpt": "",
            "has_running": False, "has_queued": False, "has_pending_decision": False,
            "references": set(), "cited_proposals": [], "timestamp": None,
        })
        st["turn_count"] += 1
        state = row["state"]
        st["has_running"] |= state in ("claimed", "delivered")
        st["has_queued"] |= state == "queued"
        st["has_pending_decision"] |= row["decision"] == "pending"
        if state == "completed":
            st["latest_completed_turn_id"] = st["latest_completed_turn_id"] or row["turn_id"]
            if not st["latest_agent_excerpt"] and row["answer"]:
                st["latest_agent_excerpt"] = _truncate_excerpt(row["answer"])
        ts = _collect_citations(row["citations"], pending_mtimes, st["references"], st["cited_proposals"])
        if st["timestamp"] is None and ts is not None:
            st["timestamp"] = ts
        if bid := _block_anchor(row["selection"], allowed):
            anchored.setdefault(bid, set()).add(tid)

    for trow in thread_rows:
        if bid := _block_anchor(trow["fork_selection"], allowed):
            anchored.setdefault(bid, set()).add(trow["id"])

    discussions: dict[str, list[dict[str, Any]]] = {}
    for bid in ordered_blocks:
        if not (tids := anchored.get(bid)):
            continue
        attributed = {pid for tid in tids if tid in stats for pid in stats[tid]["cited_proposals"]}
        ranked: list[tuple[tuple[int, int, int, str], dict[str, Any]]] = []
        for tid in tids:
            if (trow := threads_by_id.get(tid)) is None:
                continue
            st = stats.get(tid)
            cited = list(st["cited_proposals"]) if st else []
            for _mtime, pid in block_proposals.get(bid, ()):
                if pid not in attributed and pid not in cited:
                    cited.append(pid)
            pending_count = len(cited)
            if (st and st["has_pending_decision"]) or pending_count > 0 or (st and st["latest_turn_state"] == "failed"):
                status = "needs_you"
            elif st and st["has_running"]:
                status = "running"
            elif st and st["has_queued"]:
                status = "queued"
            else:
                status = "idle"
            updated_at = (
                st["timestamp"] if st and st["timestamp"]
                else _format_utc(max((db_mtime_ns, *(pending_mtimes[p] for p in cited))))
            )
            rank = (_STATUS_PRIORITY[status], -(st["latest_turn_seq"] if st else 0), -int(trow["thread_seq"]), tid)
            ranked.append((rank, {
                "block_id": bid, "thread_id": tid, "title": trow["title"], "status": status,
                "paused": bool(trow["manual_pause"] or trow["pause_id"]),
                "turn_count": st["turn_count"] if st else 0,
                "latest_turn_id": st["latest_turn_id"] if st else None,
                "latest_completed_turn_id": st["latest_completed_turn_id"] if st else None,
                "latest_agent_excerpt": st["latest_agent_excerpt"] if st else "",
                "reference_count": len(st["references"]) if st else 0,
                "pending_proposal_count": pending_count,
                "latest_proposal_id": cited[0] if cited else None,
                "updated_at": updated_at,
            }))
        ranked.sort(key=lambda item: item[0])
        discussions[bid] = [item[1] for item in ranked[:limit_per_block]]
    return _reply(snapshot, page, discussions)


def handle(
    project: NotebookProject, owner: Path, action: str, params: dict[str, Any]
) -> dict[str, Any]:
    """Dispatch read-only inline discussion actions for NotebookStudio."""
    if action == "block_discussions":
        return block_discussions(project, owner, params)
    raise OutlineDiscussionError("unsupported_outline_action", action)
