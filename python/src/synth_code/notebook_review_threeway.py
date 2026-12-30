"""Three-way proposal diff, per-hunk grouped review, and safe post-accept undo (§6.4)."""

from __future__ import annotations

import copy
import difflib
import json
import re
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from .notebook_lean_edit import review_claims
from .notebook_project import ProjectError
from .notebook_review_state import ReviewError, ReviewErrorCode, is_state, put_block, without_record
from .notebook_widgets_schema import block_review_text

if TYPE_CHECKING:
    from .notebook_review import ReviewStore

__all__ = (
    "THREE_WAY_SCHEMA",
    "ConflictStatus",
    "HunkDecision",
    "HunkState",
    "compute_line_diff",
    "compute_word_diff",
    "record_group_accept_hunks",
    "resolve_hunks",
    "three_way",
    "undo_accepted",
    "validate_hunk_states",
)

THREE_WAY_SCHEMA = "synth.notebook-review-threeway.v1"
_WORD_TOKEN = re.compile(r"\S+|\s+")
_HUNK_STATES = frozenset({"pending", "accepted", "rejected", "undone"})
_HUNK_FIELDS = frozenset({
    "state", "accepted_revision", "undone_revision",
    "pre_accept_snapshot", "pre_accept_digest", "post_accept_digest", "provenance",
})


class ConflictStatus(StrEnum):
    """Live three-way comparison status for a single review hunk."""

    CLEAN = "clean"
    CONCURRENT_EDIT = "concurrent_edit"
    ALREADY_APPLIED = "already_applied"
    TARGET_DELETED = "target_deleted"


class HunkDecision(StrEnum):
    """Per-hunk resolution action inside a grouped proposal."""

    ACCEPT = "accept"
    REJECT = "reject"


class HunkState(StrEnum):
    """Persisted lifecycle state of a single hunk."""

    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNDONE = "undone"


def _extract_text(state: Mapping[str, Any] | None) -> str:
    if not state:
        return ""
    if isinstance(state.get("text"), str):
        return state["text"]
    block = state.get("block")
    if isinstance(block, Mapping) and isinstance(block.get("text"), str):
        return block_review_text(block)
    return ""


def compute_line_diff(before: str, after: str) -> dict[str, Any]:
    """Compute deterministic line-level diff spans from ``before`` to ``after``."""
    old_lines = before.splitlines()
    new_lines = after.splitlines()
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    spans = [
        {"op": tag, "a_start": i1, "a_end": i2, "b_start": j1, "b_end": j2,
         "before": old_lines[i1:i2], "after": new_lines[j1:j2]}
        for tag, i1, i2, j1, j2 in matcher.get_opcodes()
    ]
    return {"changed": before != after, "spans": spans}


def compute_word_diff(before: str, after: str) -> dict[str, Any]:
    """Compute deterministic whitespace-preserving word-level diff spans."""
    old_tokens = _WORD_TOKEN.findall(before)
    new_tokens = _WORD_TOKEN.findall(after)
    matcher = difflib.SequenceMatcher(a=old_tokens, b=new_tokens, autojunk=False)
    spans = [
        {"op": tag, "before": "".join(old_tokens[i1:i2]), "after": "".join(new_tokens[j1:j2])}
        for tag, i1, i2, j1, j2 in matcher.get_opcodes()
    ]
    return {"changed": before != after, "spans": spans}


def _diff_pair(before: str, after: str) -> dict[str, Any]:
    return {
        "changed": before != after,
        "lines": compute_line_diff(before, after)["spans"],
        "words": compute_word_diff(before, after)["spans"],
    }


def validate_hunk_states(hunk_states: Any, edit_count: int) -> None:
    """Strictly validate persisted per-hunk states on load (fail-closed)."""
    from .notebook_review import _digest

    if not isinstance(hunk_states, dict):
        raise ReviewError(ReviewErrorCode.INVALID, "hunk_states must be an object")
    for raw_key, entry in hunk_states.items():
        if not isinstance(raw_key, str) or not raw_key.isdigit():
            raise ReviewError(ReviewErrorCode.INVALID, "invalid hunk index key")
        idx = int(raw_key)
        if idx < 0 or idx >= edit_count or not isinstance(entry, dict):
            raise ReviewError(ReviewErrorCode.INVALID, "hunk index out of range")
        if set(entry) != _HUNK_FIELDS or entry["state"] not in _HUNK_STATES:
            raise ReviewError(ReviewErrorCode.INVALID, "invalid hunk state record")
        snap, pre_digest = entry["pre_accept_snapshot"], entry["pre_accept_digest"]
        if snap is not None and (not isinstance(snap, dict) or pre_digest != _digest(snap)):
            raise ReviewError(ReviewErrorCode.INVALID, "hunk pre_accept digest mismatch")


def _hunk_record(
    state: HunkState | str,
    provenance: dict[str, Any],
    *,
    accepted_revision: str | None = None,
    undone_revision: str | None = None,
    pre_snap: dict[str, Any] | None = None,
    pre_digest: str | None = None,
    post_digest: str | None = None,
) -> dict[str, Any]:
    return {
        "state": str(state),
        "accepted_revision": accepted_revision,
        "undone_revision": undone_revision,
        "pre_accept_snapshot": pre_snap,
        "pre_accept_digest": pre_digest,
        "post_accept_digest": post_digest,
        "provenance": provenance,
    }


def _default_hunk_entry(
    proposal: Mapping[str, Any], group: Mapping[str, Any], idx: int, edit: Mapping[str, Any]
) -> dict[str, Any]:
    prov = _hunk_provenance(proposal, group, idx, edit)
    group_state = group["state"]
    if group_state == "accepted":
        return _hunk_record(
            HunkState.ACCEPTED, prov, accepted_revision=group.get("accepted_revision"),
            pre_snap=copy.deepcopy(edit["before"]), pre_digest=edit["before_sha256"],
            post_digest=edit["after_sha256"],
        )
    if group_state == "undone":
        return _hunk_record(
            HunkState.UNDONE, prov, accepted_revision=group.get("accepted_revision"),
            undone_revision=group.get("undone_revision"), pre_snap=copy.deepcopy(edit["before"]),
            pre_digest=edit["before_sha256"], post_digest=edit["after_sha256"],
        )
    return _hunk_record(HunkState.REJECTED if group_state == "rejected" else HunkState.PENDING, prov)


def _hunk_provenance(
    proposal: Mapping[str, Any], group: Mapping[str, Any], idx: int, edit: Mapping[str, Any]
) -> dict[str, Any]:
    return {
        "proposal_id": proposal["id"],
        "group_id": group["id"],
        "hunk_index": idx,
        "author": proposal["author"],
        "agent_id": proposal["agent_id"],
        "grant_id": proposal["grant_id"],
        "base_revision": proposal["base_revision"],
        "citations": list(group.get("citations", [])),
        "affected_claims": list(group.get("affected_claims", [])),
        "before_sha256": edit["before_sha256"],
        "after_sha256": edit["after_sha256"],
    }


def _is_as_accepted(
    live: Mapping[str, Any], edit: Mapping[str, Any], entry: Mapping[str, Any], provenance: Mapping[str, Any]
) -> bool:
    """Whether a target is as it was when its change was accepted. 0.0.7 counted the record of the writers too."""
    from .notebook_review import _digest

    digest = entry.get("post_accept_digest")
    if digest is None or _digest(live) == digest:
        return digest is not None
    after = edit["after"]
    if digest != edit["after_sha256"] and after.get("block") is not None:
        try:
            metadata = _merge_block_provenance(after["block"]["metadata"], provenance)
        except ReviewError:
            return False
        after = {**after, "block": {**after["block"], "metadata": metadata}}
    return _digest(after) == digest and is_state(live, after)


def _ensure_hunk_states(proposal: Mapping[str, Any], group: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw = group.get("hunk_states")
    states: dict[str, dict[str, Any]] = {}
    for idx, edit in enumerate(group["edits"]):
        key = str(idx)
        if isinstance(raw, dict) and key in raw:
            states[key] = copy.deepcopy(raw[key])
        else:
            states[key] = _default_hunk_entry(proposal, group, idx, edit)
    return states


def record_group_accept_hunks(proposal: Mapping[str, Any], group: dict[str, Any]) -> None:
    """Populate exact pre/post digest records when a whole group is accepted."""
    rev = group.get("accepted_revision")
    group["hunk_states"] = {
        str(idx): _hunk_record(
            HunkState.ACCEPTED, _hunk_provenance(proposal, group, idx, edit),
            accepted_revision=rev, pre_snap=copy.deepcopy(edit["before"]),
            pre_digest=edit["before_sha256"], post_digest=edit["after_sha256"],
        )
        for idx, edit in enumerate(group["edits"])
    }


def _recompute_group_state(group: dict[str, Any], states: Mapping[str, Mapping[str, Any]]) -> str:
    values = [states[str(idx)]["state"] for idx in range(len(group["edits"]))]
    if any(v == HunkState.PENDING for v in values):
        return "pending"
    if all(v == HunkState.ACCEPTED for v in values):
        return "accepted"
    if all(v == HunkState.REJECTED for v in values):
        return "rejected"
    if any(v == HunkState.ACCEPTED for v in values):
        return "partially_accepted"
    if any(v == HunkState.UNDONE for v in values):
        return "undone"
    return "rejected"


def _merge_block_provenance(metadata_raw: str, provenance: Mapping[str, Any]) -> str:
    base: dict[str, Any] = {}
    if metadata_raw:
        parsed = json.loads(metadata_raw)
        if isinstance(parsed, dict):
            base = dict(parsed)
    base["review_provenance"] = {
        "proposal_id": provenance["proposal_id"],
        "group_id": provenance["group_id"],
        "hunk_index": provenance["hunk_index"],
        "author": provenance["author"],
        "agent_id": provenance["agent_id"],
        "grant_id": provenance["grant_id"],
        "base_revision": provenance["base_revision"],
        "citations": provenance["citations"],
        "before_sha256": provenance["before_sha256"],
    }
    encoded = json.dumps(base, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(encoded) > 65536:
        raise ReviewError(ReviewErrorCode.LIMIT, "block provenance metadata length")
    return encoded


def _hunk_three_way(
    store: ReviewStore,
    proposal: Mapping[str, Any],
    group: Mapping[str, Any],
    idx: int,
    edit: Mapping[str, Any],
    entry: Mapping[str, Any],
) -> dict[str, Any]:
    from .notebook_review import _digest

    original = _extract_text(edit["before"])
    proposed = _extract_text(edit["after"])
    hunk_state = entry["state"]

    live_state: dict[str, Any] | None = None
    unavailable_code: str | None = None
    try:
        live_state = store._state(edit)
    except ReviewError as exc:
        unavailable_code = str(exc.code)

    current_text: str | None = None
    current_sha: str | None = None
    if live_state is None:
        conflict = ConflictStatus.TARGET_DELETED
    else:
        current_text = _extract_text(live_state)
        current_sha = _digest(live_state)
        provenance = _hunk_provenance(proposal, group, idx, edit)
        is_accepted = hunk_state == HunkState.ACCEPTED and _is_as_accepted(live_state, edit, entry, provenance)
        if is_accepted or is_state(live_state, edit["after"]):
            conflict = ConflictStatus.ALREADY_APPLIED
        elif is_state(live_state, edit["before"]):
            conflict = ConflictStatus.CLEAN
        else:
            conflict = ConflictStatus.CONCURRENT_EDIT

    can_accept = hunk_state == HunkState.PENDING and conflict is ConflictStatus.CLEAN
    can_reject = hunk_state == HunkState.PENDING
    can_undo = live_state is not None and is_accepted and entry.get("pre_accept_snapshot") is not None
    undo_blocked_reason: str | None = None
    if hunk_state == HunkState.ACCEPTED and not can_undo:
        undo_blocked_reason = str(ReviewErrorCode.UNDO_CONCURRENT_EDIT)

    stale_retained = hunk_state in (HunkState.REJECTED, HunkState.UNDONE) or (
        hunk_state == HunkState.PENDING
        and conflict in (ConflictStatus.CONCURRENT_EDIT, ConflictStatus.TARGET_DELETED)
    )
    diff_orig_curr = (
        _diff_pair(original, current_text)
        if current_text is not None
        else {"changed": True, "lines": [], "words": []}
    )
    diff_orig_prop = _diff_pair(original, proposed)
    diff_curr_prop = (
        _diff_pair(current_text, proposed)
        if current_text is not None
        else {"changed": True, "lines": [], "words": []}
    )

    block_after = edit["after"].get("block") if isinstance(edit["after"], Mapping) else None
    return {
        "hunk_index": idx,
        "hunk_id": f"{group['id']}:{idx}",
        "kind": edit["kind"],
        "target": edit["target"],
        "page_id": edit["after"].get("page") if isinstance(edit["after"], Mapping) else None,
        "block_id": block_after.get("id") if isinstance(block_after, Mapping) else None,
        "original": original,
        "current": current_text,
        "proposed": proposed,
        "claims": review_claims(edit["target"], original, proposed) if edit["kind"] == "file" else [],
        "original_sha256": edit["before_sha256"],
        "current_sha256": current_sha,
        "proposed_sha256": edit["after_sha256"],
        "current_unavailable": unavailable_code,
        "conflict_status": str(conflict),
        "hunk_state": hunk_state,
        "stale_retained": stale_retained,
        "can_accept": can_accept,
        "can_reject": can_reject,
        "can_undo": can_undo,
        "undo_blocked_reason": undo_blocked_reason,
        "pre_accept_digest": entry.get("pre_accept_digest"),
        "post_accept_digest": entry.get("post_accept_digest"),
        "accepted_revision": entry.get("accepted_revision"),
        "undone_revision": entry.get("undone_revision"),
        "diff_original_to_current": diff_orig_curr,
        "diff_original_to_proposed": diff_orig_prop,
        "diff_current_to_proposed": diff_curr_prop,
        "provenance": entry.get("provenance") or _hunk_provenance(proposal, group, idx, edit),
    }


def _build_three_way(
    store: ReviewStore, proposal: Mapping[str, Any], group_id: str | None = None
) -> dict[str, Any]:
    from .notebook_review import _group

    groups = [_group(proposal, group_id)] if group_id is not None else list(proposal["groups"])
    group_views: list[dict[str, Any]] = []
    for grp in groups:
        states = _ensure_hunk_states(proposal, grp)
        hunks = [
            _hunk_three_way(store, proposal, grp, idx, edit, states[str(idx)])
            for idx, edit in enumerate(grp["edits"])
        ]
        summary = {
            "total": len(hunks),
            **{
                str(s): sum(1 for h in hunks if h["conflict_status"] == s)
                for s in ConflictStatus
            },
            **{
                str(s): sum(1 for h in hunks if h["hunk_state"] == s)
                for s in HunkState
            },
            "stale_retained": sum(1 for h in hunks if h["stale_retained"]),
            "undoable": sum(1 for h in hunks if h["can_undo"]),
        }
        group_views.append(
            {
                "group_id": grp["id"],
                "state": grp["state"],
                "citations": list(grp.get("citations", [])),
                "affected_claims": list(grp.get("affected_claims", [])),
                "summary": summary,
                "hunks": hunks,
            }
        )
    return {
        "schema": THREE_WAY_SCHEMA, "proposal_id": proposal["id"],
        "project_id": proposal["project_id"], "base_revision": proposal["base_revision"],
        "current_revision": store.project.read().revision, "author": proposal["author"],
        "agent_id": proposal["agent_id"], "grant_id": proposal["grant_id"], "groups": group_views,
    }


def three_way(
    store: ReviewStore, proposal_id: str, group_id: str | None = None
) -> dict[str, Any]:
    """Compute exact 3-column Original | Current | Proposed diff for a proposal."""
    with store._locked() as directory:
        proposal = store._get(directory, proposal_id)
        return _build_three_way(store, proposal, group_id=group_id)


def _parse_hunk_decisions(
    decisions: Any, edit_count: int
) -> list[tuple[int, HunkDecision]]:
    from .notebook_review import _mapping

    if not isinstance(decisions, (list, tuple)) or not decisions:
        raise ReviewError(ReviewErrorCode.INVALID, "decisions must be a non-empty list")
    parsed: list[tuple[int, HunkDecision]] = []
    seen: set[int] = set()
    for item in decisions:
        row = _mapping(item, {"hunk_index", "decision"})
        idx = row["hunk_index"]
        if type(idx) is not int or idx < 0 or idx >= edit_count or idx in seen:
            raise ReviewError(ReviewErrorCode.INVALID, "invalid hunk_index")
        raw_dec = row["decision"]
        if raw_dec not in (HunkDecision.ACCEPT, HunkDecision.REJECT):
            raise ReviewError(ReviewErrorCode.INVALID, "invalid hunk decision")
        seen.add(idx)
        parsed.append((idx, HunkDecision(raw_dec)))
    return parsed


def resolve_hunks(
    store: ReviewStore,
    proposal_id: str,
    group_id: str,
    decisions: Sequence[Mapping[str, Any]],
    *,
    grant_checker: Any = None,
) -> dict[str, Any]:
    """Accept or reject individual hunks in a grouped edit with provenance and fail-closed safety."""
    from . import notebook_review as nr

    with store._locked() as directory:
        proposal = store._get(directory, proposal_id)
        group = nr._group(proposal, group_id)
        if group["state"] in {"applying", "undoing"}:
            raise ReviewError(ReviewErrorCode.RECOVERY, "group requires recovery first")
        edits = group["edits"]
        parsed = _parse_hunk_decisions(decisions, len(edits))
        states = _ensure_hunk_states(proposal, group)

        to_accept: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
        to_reject: list[int] = []
        for idx, decision in parsed:
            entry = states[str(idx)]
            if entry["state"] != HunkState.PENDING:
                raise ReviewError(ReviewErrorCode.CONFLICT, f"hunk {idx} is already {entry['state']}")
            edit = edits[idx]
            if decision is HunkDecision.REJECT:
                to_reject.append(idx)
                continue
            store._check(proposal, edit["target"], grant_checker)
            live = store._state(edit)
            if not is_state(live, edit["before"]):
                raise ReviewError(ReviewErrorCode.CONFLICT, f"concurrent edit on target {edit['target']}")
            to_accept.append((idx, edit, copy.deepcopy(live)))

        # Who the lines count for is known before anything is written: without it nothing is accepted.
        block_accepts = [(idx, edit) for idx, edit, _p in to_accept if edit["kind"] != "file"]
        if block_accepts:
            current = store.project.read()
            pages, authors = current.pages, store.authors(directory, proposal, group)
            for idx, edit in block_accepts:
                prov = _hunk_provenance(proposal, group, idx, edit)
                after_block = {**without_record(edit["after"])["block"]}
                after_block["metadata"] = _merge_block_provenance(after_block.get("metadata") or "", prov)
                said = authors.accepted(pages, edit)
                pages = put_block(pages, edit["after"]["page"], after_block["id"], after_block, said)
        if to_accept:
            group["state"] = "applying"
            group["attempted"] = []
            group["history"].append("resolve_hunks:applying")
            store._save(directory, proposal)
            for idx, edit, pre_snap in to_accept:
                if edit["kind"] == "file":
                    group["attempted"].append(idx)
                    store._save(directory, proposal)
                    nr._native_write(store.project.root, edit["target"], pre_snap, edit["after"])

            if block_accepts:
                group["attempted"].extend(idx for idx, _e in block_accepts)
                store._save(directory, proposal)
                try:
                    store.project.save(current.revision, title=current.title, pages=pages)
                except ProjectError as exc:
                    raise ReviewError(ReviewErrorCode.CONFLICT, "notebook changed during hunk resolution") from exc

        new_rev = store.project.read().revision
        for idx, edit, pre_snap in to_accept:
            post_live = store._state(edit)
            states[str(idx)] = _hunk_record(
                HunkState.ACCEPTED, _hunk_provenance(proposal, group, idx, edit),
                accepted_revision=new_rev, pre_snap=pre_snap,
                pre_digest=nr._digest(pre_snap), post_digest=nr._digest(post_live),
            )
        for idx in to_reject:
            states[str(idx)] = _hunk_record(
                HunkState.REJECTED, _hunk_provenance(proposal, group, idx, edits[idx])
            )

        group["hunk_states"] = states
        group["attempted"] = []
        if to_accept:
            group["accepted_revision"] = new_rev
        next_state = _recompute_group_state(group, states)
        group["state"] = next_state
        group["history"].append(f"resolve_hunks:{next_state}")
        store._save(directory, proposal)
        return {
            "proposal": proposal, "group_id": group_id,
            "accepted_hunks": [idx for idx, _e, _p in to_accept], "rejected_hunks": to_reject,
            "three_way": _build_three_way(store, proposal, group_id=group_id),
        }


def undo_accepted(
    store: ReviewStore,
    proposal_id: str,
    group_id: str,
    hunk_indexes: Sequence[int] | None = None,
) -> dict[str, Any]:
    """Safely undo accepted hunk(s) ONLY IF live digests still match post_accept_digest."""
    from . import notebook_review as nr

    with store._locked() as directory:
        proposal = store._get(directory, proposal_id)
        group = nr._group(proposal, group_id)
        if group["state"] in {"applying", "undoing"}:
            raise ReviewError(ReviewErrorCode.RECOVERY, "group requires recovery first")
        edits = group["edits"]
        states = _ensure_hunk_states(proposal, group)

        if hunk_indexes is None:
            targets = [i for i in range(len(edits)) if states[str(i)]["state"] == HunkState.ACCEPTED]
            if not targets:
                raise ReviewError(ReviewErrorCode.CONFLICT, "no accepted hunks to undo")
        else:
            if not isinstance(hunk_indexes, (list, tuple)) or not hunk_indexes:
                raise ReviewError(ReviewErrorCode.INVALID, "hunk_indexes must be a non-empty list")
            targets, seen = [], set()
            for idx in hunk_indexes:
                if type(idx) is not int or idx < 0 or idx >= len(edits) or idx in seen:
                    raise ReviewError(ReviewErrorCode.INVALID, "invalid hunk_index")
                seen.add(idx)
                targets.append(idx)

        verified: list[tuple[int, dict[str, Any], dict[str, Any], dict[str, Any]]] = []
        for idx in targets:
            entry = states[str(idx)]
            if entry["state"] != HunkState.ACCEPTED:
                raise ReviewError(ReviewErrorCode.CONFLICT, f"hunk {idx} is {entry['state']}, not accepted")
            pre_snap, pre_digest, post_digest = (
                entry.get("pre_accept_snapshot"), entry.get("pre_accept_digest"), entry.get("post_accept_digest"),
            )
            if not isinstance(pre_snap, dict) or pre_digest != nr._digest(pre_snap) or not post_digest:
                raise ReviewError(ReviewErrorCode.INVALID, f"hunk {idx} missing undo snapshot")
            edit = edits[idx]
            try:
                live = store._state(edit)
            except ReviewError as exc:
                raise ReviewError(
                    ReviewErrorCode.UNDO_CONCURRENT_EDIT, f"target unavailable after accept: {edit['target']}"
                ) from exc
            if not _is_as_accepted(live, edit, entry, _hunk_provenance(proposal, group, idx, edit)):
                raise ReviewError(
                    ReviewErrorCode.UNDO_CONCURRENT_EDIT, f"target edited after accept: {edit['target']}"
                )
            verified.append((idx, edit, live, pre_snap))

        block_undos = [(idx, edit, pre_snap) for idx, edit, _l, pre_snap in verified if edit["kind"] != "file"]
        if block_undos:
            current = store.project.read()
            pages, authors = current.pages, store.authors(directory, proposal, group)
            for _idx, edit, pre_snap in block_undos:
                said = authors.taken_back(pages, edit)
                pages = put_block(pages, pre_snap["page"], edit["after"]["block"]["id"], pre_snap["block"], said)
        group["state"] = "undoing"
        group["attempted"] = []
        group["history"].append("undo_accepted:undoing")
        store._save(directory, proposal)
        for idx, edit, live, pre_snap in verified:
            if edit["kind"] == "file":
                group["attempted"].append(idx)
                store._save(directory, proposal)
                nr._native_write(store.project.root, edit["target"], live, pre_snap)

        if block_undos:
            group["attempted"].extend(idx for idx, _e, _p in block_undos)
            store._save(directory, proposal)
            try:
                store.project.save(current.revision, title=current.title, pages=pages)
            except ProjectError as exc:
                raise ReviewError(ReviewErrorCode.UNDO_CONCURRENT_EDIT, "notebook changed during undo") from exc

        undone_rev = store.project.read().revision
        for idx, _e, _l, _p in verified:
            states[str(idx)] = {**states[str(idx)], "state": str(HunkState.UNDONE), "undone_revision": undone_rev}
        group["hunk_states"] = states
        group["attempted"] = []
        group["undone_revision"] = undone_rev
        next_state = _recompute_group_state(group, states)
        group["state"] = next_state
        group["history"].append(f"undo_accepted:{next_state}")
        store._save(directory, proposal)
        return {
            "proposal": proposal, "group_id": group_id,
            "undone_hunks": [idx for idx, _e, _l, _p in verified], "undone_revision": undone_rev,
            "three_way": _build_three_way(store, proposal, group_id=group_id),
        }
