"""Fail-closed cross-thread handoff bundle generator and reader for kept questions (SUB-1709/1953).

Enforces selection-digest and live notebook_access verification at BOTH delivery and open time,
filters unauthorized/revoked items before counting or summarizing, and strictly excludes prior
thread transcripts and grants.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import notebook_access as access
from . import notebook_threads as threads
from .limits_python import LIMITS as PY_LIMITS
from .notebook_access_refusal import AccessError
from .notebook_keep_question import (
    _ID_RE,
    _SHA256_RE,
    KeepQuestionError,
    KeepQuestionErrorCode,
    _assert_no_machine_paths,
    _check_owner_and_project,
    _digest,
    _now,
    _owner_lock,
    _read_store,
    _require_id,
    _require_text,
    _write_store,
    commit_keep,
    inspect_question_keeps,
    preview_keep,
    undo_keep,
)
from .notebook_project import NotebookProject, new_id

__all__ = (
    "HANDOFF_BUNDLE_SCHEMA",
    "finalize_handoff_bundle",
    "handle",
    "open_handoff_bundle",
    "preview_handoff_bundle",
    "research_log_snapshot",
)

HANDOFF_BUNDLE_SCHEMA = "synth.keep-question-handoff.v1"
_HANDOFF_STORE_FILE = "keep-question-handoffs.json"
_MAX_HANDOFF_BUNDLES = PY_LIMITS.keep_handoff_bundles


def _check_thread_and_grant(
    project: NotebookProject,
    owner: Path,
    *,
    recipient_thread_id: str,
    agent_id: str,
    grant_id: str,
    required_targets: Sequence[str],
) -> tuple[dict[str, Any], list[str]]:
    """Fail-closed verification of Thread B existence and current active read access."""
    thread = next(
        (row for row in recipient_threads(project, owner) if row["thread_id"] == recipient_thread_id),
        None,
    )
    if thread is None:
        raise KeepQuestionError(KeepQuestionErrorCode.ACCESS_DENIED, "recipient unavailable")
    for target in required_targets:
        try:
            access.check_dispatch(project, owner, agent_id, grant_id, target)
        except AccessError as exc:
            raise KeepQuestionError(
                KeepQuestionErrorCode.ACCESS_DENIED, f"access refused for {target}: {exc}"
            ) from exc
    grants = access.handle(project, owner, "grant/list", {})["grants"]
    grant_row = next((g for g in grants if g["grant_id"] == grant_id and g["agent_id"] == agent_id), None)
    if grant_row is None or grant_row["revoked"]:
        raise KeepQuestionError(KeepQuestionErrorCode.ACCESS_DENIED, "grant not active")
    return thread, sorted(str(t) for t in grant_row["targets"])


def _sources(item: Mapping[str, Any]) -> set[str]:
    """A reviewed item also discloses its dependencies and their change history."""
    return {item["source_path"], *(path for path, _ in item["input_digests"])}


def _build_handoff_bundle(
    project: NotebookProject, owner: Path, params: Mapping[str, Any]
) -> dict[str, Any]:
    snapshot = _check_owner_and_project(project, owner, params)
    question_block_id = _require_id(params.get("question_block_id"), "question_block_id")
    recipient_thread_id = _require_id(params.get("recipient_thread_id"), "recipient_thread_id")
    recipient_agent_id = _require_id(params.get("recipient_agent_id"), "recipient_agent_id")
    recipient_grant_id = _require_id(params.get("recipient_grant_id"), "recipient_grant_id")
    prompt = _require_text(params.get("prompt", ""), "prompt", required=False)

    explicit_ids = params.get("keep_ids")
    if explicit_ids is not None and (
        not isinstance(explicit_ids, list)
        or not all(isinstance(x, str) and _ID_RE.fullmatch(x) for x in explicit_ids)
        or len(set(explicit_ids)) != len(explicit_ids)
    ):
        raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, "invalid keep_ids")
    excluded_ids = params.get("excluded_keep_ids", [])
    if not isinstance(excluded_ids, list) or any(not isinstance(x, str) for x in excluded_ids):
        raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, "invalid excluded_keep_ids")
    excluded_set = set(excluded_ids)

    recipient_thread, grant_targets = _check_thread_and_grant(
        project,
        owner,
        recipient_thread_id=recipient_thread_id,
        agent_id=recipient_agent_id,
        grant_id=recipient_grant_id,
        required_targets=(question_block_id,),
    )
    grant_target_set = set(grant_targets)

    inspected = inspect_question_keeps(
        project, owner, {"question_block_id": question_block_id, "include_withdrawn": True}
    )
    by_id = {item["keep_id"]: item for item in inspected["items"]}

    chosen: list[dict[str, Any]] = []
    if explicit_ids is not None:
        for kid in explicit_ids:
            if kid in excluded_set:
                continue
            item = by_id.get(kid)
            if item is None:
                raise KeepQuestionError(KeepQuestionErrorCode.UNKNOWN_ITEM, f"unknown keep_id: {kid}")
            if item["withdrawn"]:
                raise KeepQuestionError(
                    KeepQuestionErrorCode.REVOKED_EXCERPT, f"kept item {kid} was withdrawn/revoked"
                )
            if not _sources(item) <= grant_target_set:
                raise KeepQuestionError(
                    KeepQuestionErrorCode.ACCESS_DENIED,
                    "recipient lacks access to selected evidence",
                )
            chosen.append(item)
    else:
        # Filter unauthorized and withdrawn items BEFORE counting, summarizing, or hashing.
        for item in inspected["items"]:
            if item["keep_id"] in excluded_set or item["withdrawn"]:
                continue
            if not _sources(item) <= grant_target_set:
                continue
            chosen.append(item)

    selected_targets = sorted({question_block_id}.union(*map(_sources, chosen)))
    if chosen:
        _check_thread_and_grant(
            project,
            owner,
            recipient_thread_id=recipient_thread_id,
            agent_id=recipient_agent_id,
            grant_id=recipient_grant_id,
            required_targets=selected_targets,
        )

    digest_basis = {
        "schema": HANDOFF_BUNDLE_SCHEMA,
        "project_id": snapshot.project_id,
        "project_revision": snapshot.revision,
        "question_block_id": question_block_id,
        "question_claim_digest": inspected["question_claim_digest"],
        "question_text": inspected["question_text"],
        "current_assumptions": inspected["current_assumptions"],
        "recipient_thread_id": recipient_thread_id,
        "recipient_agent_id": recipient_agent_id,
        "recipient_grant_id": recipient_grant_id,
        "recipient_grant_targets": selected_targets,
        "prompt": prompt,
        "items": chosen,
    }
    _assert_no_machine_paths(digest_basis)
    return {
        "schema": HANDOFF_BUNDLE_SCHEMA,
        "selection_digest": _digest(digest_basis),
        "project_id": snapshot.project_id,
        "project_revision": snapshot.revision,
        "question": {
            "page_id": inspected["page_id"],
            "block_id": question_block_id,
            "text": inspected["question_text"],
            "claim_digest": inspected["question_claim_digest"],
            "current_assumptions": inspected["current_assumptions"],
        },
        "recipient": {
            "thread_id": recipient_thread_id,
            "thread_title": recipient_thread["title"],
            "agent_id": recipient_agent_id,
            "grant_id": recipient_grant_id,
            "permitted_targets": selected_targets,
        },
        "prompt": prompt,
        "transcript_excluded": True,
        "source_thread_id": None,
        "proposed_next_check_requires_approval": True,
        "item_count": len(chosen),
        "stale_item_count": sum(1 for item in chosen if item["freshness"] in {"stale", "missing"}),
        "items": chosen,
    }


def preview_handoff_bundle(
    project: NotebookProject, owner: Path, params: Mapping[str, Any]
) -> dict[str, Any]:
    """Preview a reviewed cross-thread handoff bundle for Fresh Thread B without delivering it."""
    bundle = _build_handoff_bundle(project, owner, params)
    return {"selection_digest": bundle["selection_digest"], "requires_review": True, "bundle": bundle}


def finalize_handoff_bundle(
    project: NotebookProject, owner: Path, params: Mapping[str, Any]
) -> dict[str, Any]:
    """Verify reviewed selection_digest and current access, then persist immutable handoff bundle."""
    expected_digest = params.get("selection_digest")
    if not isinstance(expected_digest, str) or not _SHA256_RE.fullmatch(expected_digest):
        raise KeepQuestionError(
            KeepQuestionErrorCode.STALE_HANDOFF_DRAFT, "valid reviewed selection_digest is required"
        )
    bundle = _build_handoff_bundle(project, owner, params)
    if bundle["selection_digest"] != expected_digest:
        raise KeepQuestionError(
            KeepQuestionErrorCode.STALE_HANDOFF_DRAFT,
            "question, assumptions, sources, or access changed since handoff preview; review again",
        )
    record = {"bundle_id": f"handoff-{new_id()}", "created_at": _now(), **bundle}
    _assert_no_machine_paths(record)
    with _owner_lock(owner, exclusive=True) as dir_fd:
        store_data = _read_store(dir_fd, _HANDOFF_STORE_FILE, HANDOFF_BUNDLE_SCHEMA)
        bundles: list[dict[str, Any]] = list(store_data["projects"].get(bundle["project_id"], []))
        # A lost acknowledgment must not consume another slot. Recheck live access
        # and the complete reviewed payload above before returning an earlier receipt.
        for prior in bundles:
            if prior["selection_digest"] == expected_digest:
                return {
                    "bundle_id": prior["bundle_id"],
                    "selection_digest": expected_digest,
                    "bundle": {**bundle, "bundle_id": prior["bundle_id"], "created_at": prior["created_at"]},
                }
        if len(bundles) >= _MAX_HANDOFF_BUNDLES:
            raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, "handoff bundle limit reached")
        bundles.append(record)
        store_data["projects"][bundle["project_id"]] = bundles
        _write_store(dir_fd, _HANDOFF_STORE_FILE, store_data)
    return {
        "bundle_id": record["bundle_id"],
        "selection_digest": record["selection_digest"],
        "bundle": record,
    }


def open_handoff_bundle(
    project: NotebookProject, owner: Path, params: Mapping[str, Any]
) -> dict[str, Any]:
    """Fail-closed reader for Fresh Thread B: re-verifies selection_digest, revocations & current access."""
    snapshot = _check_owner_and_project(project, owner, params)
    bundle_id = _require_id(params.get("bundle_id"), "bundle_id")
    expected_digest = params.get("expected_selection_digest")
    if not isinstance(expected_digest, str) or not _SHA256_RE.fullmatch(expected_digest):
        raise KeepQuestionError(
            KeepQuestionErrorCode.STALE_HANDOFF_DRAFT, "expected_selection_digest is required"
        )
    recipient_thread_id = _require_id(params.get("recipient_thread_id"), "recipient_thread_id")
    agent_id = _require_id(params.get("agent_id"), "agent_id")
    grant_id = _require_id(params.get("grant_id"), "grant_id")

    with _owner_lock(owner, exclusive=False) as dir_fd:
        store_data = _read_store(dir_fd, _HANDOFF_STORE_FILE, HANDOFF_BUNDLE_SCHEMA)
        stored = next(
            (b for b in store_data["projects"].get(snapshot.project_id, []) if b.get("bundle_id") == bundle_id),
            None,
        )
    if stored is None:
        raise KeepQuestionError(KeepQuestionErrorCode.UNKNOWN_ITEM, f"unknown bundle_id: {bundle_id}")

    recipient = stored["recipient"]
    if (
        recipient["thread_id"] != recipient_thread_id
        or recipient["agent_id"] != agent_id
        or recipient["grant_id"] != grant_id
    ):
        raise KeepQuestionError(
            KeepQuestionErrorCode.ACCESS_DENIED, "caller identity does not match handoff recipient"
        )
    if stored["selection_digest"] != expected_digest:
        raise KeepQuestionError(KeepQuestionErrorCode.STALE_HANDOFF_DRAFT, "selection_digest mismatch")

    live = _build_handoff_bundle(
        project,
        owner,
        {
            "question_block_id": stored["question"]["block_id"],
            "recipient_thread_id": recipient_thread_id,
            "recipient_agent_id": agent_id,
            "recipient_grant_id": grant_id,
            "keep_ids": [item["keep_id"] for item in stored["items"]],
            "prompt": stored["prompt"],
        },
    )
    if live["selection_digest"] != expected_digest:
        raise KeepQuestionError(
            KeepQuestionErrorCode.STALE_HANDOFF_DRAFT,
            "handoff bundle became stale after delivery; researcher must review again",
        )
    return {
        "bundle_id": bundle_id,
        "verified": True,
        "selection_digest": live["selection_digest"],
        "bundle": live,
    }


def research_log_snapshot(
    project: NotebookProject, owner: Path, params: Mapping[str, Any]
) -> dict[str, Any]:
    """Reopen on every refresh. Only pass this replacement snapshot to Research Log."""
    bundle = open_handoff_bundle(project, owner, params)["bundle"]
    if bundle["item_count"] > 64:
        raise KeepQuestionError(
            KeepQuestionErrorCode.INVALID_PARAMS, "Research Log accepts at most 64 selected items"
        )
    items = sorted(bundle["items"], key=lambda item: (item["created_at"], item["keep_id"]))
    return {
        "workspace_label": "Kept evidence",
        "filter_kind": "all",
        "entries": [
            {
                "seq": seq,
                "ts": item["created_at"],
                "kind": "decision",
                "actor": "Notebook",
                "title": f"{item['kind']} · {item['verdict']} · {item['freshness']}",
                "outcome": "recorded",
                "artifact_ref": item["keep_id"],
            }
            for seq, item in enumerate(items, start=1)
        ],
    }


def handle(project: NotebookProject, owner: Path, action: str, params: dict[str, Any]) -> dict[str, Any]:
    """Dispatch keep_question/* owner-private studio actions."""
    if not isinstance(params, dict):
        raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, "expected parameter object")
    handlers = {
        "preview_keep": preview_keep,
        "commit_keep": commit_keep,
        "undo_keep": undo_keep,
        "inspect": inspect_question_keeps,
        "options": handoff_options,
        "handoff_preview": preview_handoff_bundle,
        "handoff_send": finalize_handoff_bundle,
        "handoff_open": open_handoff_bundle,
        "research_log_snapshot": research_log_snapshot,
    }
    if action not in handlers:
        raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, f"unknown action: {action}")
    return handlers[action](project, owner, params)


def recipient_threads(project: NotebookProject, owner: Path) -> list[dict[str, Any]]:
    """Read local and current-account titles without fetching transcripts."""
    from .notebook_model_providers import ModelProviderError, codex_binding

    snapshot = project.read()
    with threads._database(owner, project) as db:
        rows = db.execute(
            "SELECT t.id, t.title, b.binding FROM thread t LEFT JOIN thread_codex_binding b "
            "ON b.thread_id=t.id WHERE t.project_id=? ORDER BY t.rowid DESC",
            (snapshot.project_id,),
        ).fetchall()
    active = None
    if any(row["binding"] is not None for row in rows):
        try:
            active = codex_binding(snapshot.project_id)
        except ModelProviderError:
            active = None
    return [
        {"thread_id": row["id"], "title": row["title"]}
        for row in rows if row["binding"] is None or row["binding"] == active
    ]


def handoff_options(project: NotebookProject, owner: Path, params: Mapping[str, Any]) -> dict:
    """Owner selectors. Threads, grants and reviewed deliveries are independent."""
    from .notebook_outline import block_metadata

    snapshot = _check_owner_and_project(project, owner, params)
    questions = [
        {"block_id": block.id, "text": block.text}
        for page in snapshot.pages for block in page.blocks
        if isinstance(block_metadata(block).get("question"), dict)
    ]
    thread_rows = recipient_threads(project, owner)
    qid = params.get("question_block_id")
    grants = []
    if qid in {q["block_id"] for q in questions}:
        for grant in access.handle(project, owner, "grant/list", {})["grants"]:
            if grant["revoked"] or qid not in grant["targets"] or "read" not in grant["permissions"]:
                continue
            try:
                access.check_dispatch(project, owner, grant["agent_id"], grant["grant_id"], qid)
            except AccessError:
                continue
            grants.append({key: grant[key] for key in ("agent_id", "grant_id")})
    receipts = []
    agent = params.get("recipient_agent_id")
    grant_id = params.get("recipient_grant_id")
    thread_id = params.get("recipient_thread_id")
    if (
        {"agent_id": agent, "grant_id": grant_id} in grants
        and thread_id in {row["thread_id"] for row in thread_rows}
    ):
        with _owner_lock(owner, exclusive=False) as fd:
            data = _read_store(fd, _HANDOFF_STORE_FILE, HANDOFF_BUNDLE_SCHEMA)
        for record in reversed(data["projects"].get(snapshot.project_id, [])):
            recipient = record["recipient"]
            if (
                record["question"]["block_id"] != qid
                or recipient["agent_id"] != agent
                or recipient["grant_id"] != grant_id
                or recipient["thread_id"] != thread_id
            ):
                continue
            try:
                open_handoff_bundle(project, owner, {
                    "bundle_id": record["bundle_id"], "expected_selection_digest": record["selection_digest"],
                    "recipient_thread_id": thread_id, "agent_id": agent, "grant_id": grant_id,
                })
            except KeepQuestionError:
                continue
            receipts.append({key: record[key] for key in ("bundle_id", "selection_digest", "created_at")})
            if len(receipts) == 20:
                break
    return {"questions": questions[:PY_LIMITS.keep_handoff_rows], "threads": thread_rows[:PY_LIMITS.keep_handoff_rows], "grants": grants[:PY_LIMITS.keep_handoff_rows], "receipts": receipts}
