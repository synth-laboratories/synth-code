"""Optional, local decision notes. Resolve the cited source again on every use."""
from __future__ import annotations

import json
import re
import secrets
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..budgeted_recall import (
    BudgetedRecallStore,
    RecallKind,
    RecallSelection,
    RecallStatus,
    create_recall_entry,
)
from . import evidence
from .state import Session
from .storage import Local, canonical, key


def invalidate(store):
    """A later opt-in cannot revive approvals from a previous consent period."""
    store.pop("reviews", None)
    store["consent"] = secrets.token_hex(16)


def configure(local: Local, *, enabled: bool, roles: list[str]):
    if (type(enabled) is not bool or not isinstance(roles, list)
            or not set(roles) <= {"owner", "advisor", "plugin"} or (enabled and "owner" not in roles)):
        raise ValueError("invalid_history_grant")
    with local.edit("history") as store:
        if not enabled or not store.get("consent") or set(roles) != set(store.get("roles", [])):
            invalidate(store)
        store.update(active=enabled, roles=sorted(set(roles)) if enabled else [])
    return {"enabled": enabled, "roles": store["roles"]}


def _checked(value, limit=320):
    if (not isinstance(value, str) or not value.strip() or len(value.encode()) > limit
            or any(ord(c) < 32 for c in value)):
        raise ValueError("invalid_note")
    return value


def remember(session: Session, *, ref: dict, task: str, finding: str, outcome: str, rationale: str,
             evaluator: str, operation: str):
    if outcome not in {"rejected", "failed", "accepted", "inconclusive", "abandoned"}:
        raise ValueError("invalid_outcome")
    if not re.fullmatch("[a-f0-9]{64}", evaluator):
        raise ValueError("invalid_evaluator")
    local = session.local
    scope = evidence.open_ref(local, ref)
    record = {"task": _checked(task, 96), "finding": _checked(finding), "rationale": _checked(rationale),
              "outcome": outcome, "evaluator": evaluator, "ref": ref}
    if "comparison" in scope:
        _, state = session.snapshot()
        decision = state.get("decisions", {}).get(key(ref))
        if not decision or evaluator != scope["comparison"]["evaluator"]:
            raise ValueError("recorded_decision_required")
        if {"keep": "accepted", "reject": "rejected", "retest": "inconclusive"}[decision["decision"]] != outcome:
            raise ValueError("decision_outcome_mismatch")
        record["decision"] = decision["id"]
    uid = key([local.project, session.client.run, _checked(operation, 128)])
    with local.edit("history") as store:
        if not store.get("active"):
            raise ValueError("history_disabled")
        items = store.setdefault("items", [])
        for old in items:
            if old["id"] == uid:
                if any(old[k] != v for k, v in record.items()):
                    raise ValueError("history_conflict")
                return {"id": uid, "revision": old["revision"]}
        if len(items) >= 64:
            raise ValueError("history_full")
        items.append(record | {"id": uid, "revision": 1, "excluded": False})
        return {"id": uid, "revision": 1}


def edit(local: Local, uid: str, revision: int, action: str, *, correction=None):
    with local.edit("history") as store:
        items = store.get("items", [])
        if action == "erase_all":
            store.clear()
            return {"status": "erased"}
        for entry in items:
            if entry["id"] != uid:
                continue
            if entry["revision"] != revision:
                raise ValueError("note_changed")
            invalidate(store)
            if action == "forget":
                items.remove(entry)
                return {"status": "forgotten"}
            if action == "correct":
                entry["finding"] = _checked(correction)
            elif action in {"exclude", "include"}:
                entry["excluded"] = action == "exclude"
            else:
                raise ValueError("invalid_note_operation")
            entry["revision"] += 1
            return {"id": uid, "revision": entry["revision"], "excluded": entry["excluded"]}
        raise ValueError("note_missing")


def verify_source(local: Local, entry: dict, consumer: str):
    # A history grant covers a note, not raw host file access. Index-derived
    # notes additionally require the same live reader role on their source.
    role = consumer if entry["ref"]["authority"] == "local_index" else "owner"
    return evidence.open_ref(local, entry["ref"], role)


def fragment(entry):
    return {"id": entry["id"], "revision": entry["revision"], "finding": entry["finding"],
            "result": entry["outcome"], "evaluator": entry["evaluator"], "evidence": key(entry["ref"])}


def recall(local: Local, query: str, *, role="owner", evaluator=None, limit=2, budget=1024):
    terms = set(re.findall(r"\w+", _checked(query, 192).casefold()))
    if (not terms or type(limit) is not int or not 1 <= limit <= 8
            or type(budget) is not int or not 64 <= budget <= 8192):
        raise ValueError("history_budget_invalid")
    store = local.get("history")
    base = {"budget_bytes": budget, "used_bytes": 0, "selected": [], "omitted": {}, "conflict": False}
    if not store.get("active") or role not in store.get("roles", []):
        return base | {"status": "disabled"}
    ranked = []
    omitted = base["omitted"]

    def skip(reason):
        omitted[reason] = omitted.get(reason, 0) + 1

    for entry in store.get("items", []):
        if entry["excluded"] or entry["outcome"] == "abandoned":
            skip("excluded")
            continue
        text = " ".join(entry[k] for k in ("task", "finding", "rationale"))
        score = len(terms.intersection(re.findall(r"\w+", text.casefold())))
        if not score:
            skip("not_relevant")
            continue
        try:
            # The account that allowed recall must still have access to the evidence.
            verify_source(local, entry, role)
        except (ValueError, OSError):
            skip("unavailable")
            continue
        changed = evaluator is not None and evaluator != entry["evaluator"]
        if changed or entry["outcome"] == "inconclusive":
            skip("changed_evaluator" if changed else "inconclusive")
            continue
        ranked.append((-score, entry["outcome"] == "accepted", entry["id"], entry))

    included, selected = [], base["selected"]
    for _, _, _, entry in sorted(ranked):
        raw = fragment(entry)
        if len(selected) >= limit:
            skip("reference_limit")
            continue
        used = len(canonical([*included, raw]))
        if used > budget:
            skip("byte_limit")
            continue
        included.append(raw)
        selected.append(raw | {"reason": "matched_task_and_verified_source"})
        base["used_bytes"] = used
    if local.get("history") != store:
        raise ValueError("history_changed")
    outcomes = {row["result"] == "accepted" for row in selected}
    base["conflict"] = len(outcomes) > 1
    next_action = ("recheck_conflict" if base["conflict"] else "verify_prior_failure" if False in outcomes
                   else "check_current_evidence")
    return base | {"status": "active", "context": included, "next_action": next_action}


def open_note(local: Local, uid: str, revision: int):
    store = local.get("history")
    if store.get("active"):
        for item in store.get("items", []):
            if item["id"] == uid and item["revision"] == revision and not item["excluded"]:
                result = evidence.open_ref(local, item["ref"])
                if local.get("history") == store:
                    return {"note": item, "source": result}
    raise ValueError("history_unavailable")
def links(local: Local, ref):
    """IDs only. The caller has already resolved this exact source for the owner."""
    store = local.get("history")
    if not store.get("active") or "owner" not in store.get("roles", []):
        return []
    return [{"id": i["id"], "revision": i["revision"]} for i in store.get("items", [])
            if i["ref"] == ref and not i["excluded"]][:3]


# ---------------------------------------------------------------- BudgetedRecallStore bridge (SUB-302)

_COMPANION_EVIDENCE_PREFIX = "companion-ref://"

_OUTCOME_TO_RECALL_KIND: dict[str, RecallKind] = {
    "rejected": RecallKind.DEAD_END,
    "failed": RecallKind.DEAD_END,
    "accepted": RecallKind.DECISION,
    "inconclusive": RecallKind.FINDING,
    "abandoned": RecallKind.FINDING,
}


def recall_store_path(local: Local) -> Path:
    """Return the project-isolated ``BudgetedRecallStore`` path inside ``local.root``."""
    if local.root.is_symlink() or local.root.parent.is_symlink():
        raise ValueError("invalid_local_namespace")
    return local.root / "budgeted-recall.json"


def _companion_entry_id(uid: str, revision: int) -> str:
    return uid if revision <= 1 else f"{uid}:r{revision}"


def _base_companion_uid(entry_id: str) -> str:
    return entry_id.split(":r", 1)[0]


def _existing_companion_entries(target: BudgetedRecallStore, workspace_id: str) -> list[tuple[str, str]]:
    """Return ``(entry_id, status)`` metadata for companion-bridged entries in ``workspace_id``."""
    found: list[tuple[str, str]] = []
    if target.storage_path is not None and target.storage_path.is_file():
        try:
            raw = json.loads(target.storage_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        for item in raw.get("entries", []):
            if (
                isinstance(item, dict)
                and item.get("workspace_id") == workspace_id
                and str(item.get("evidence_ref", "")).startswith(_COMPANION_EVIDENCE_PREFIX)
            ):
                found.append((str(item["entry_id"]), str(item.get("status", ""))))
        return found
    for entry in getattr(target, "_entries", {}).values():
        if entry.workspace_id == workspace_id and entry.evidence_ref.startswith(_COMPANION_EVIDENCE_PREFIX):
            found.append((entry.entry_id, entry.status))
    return found


def sync_to_budgeted_recall(
    local: Local,
    *,
    store: BudgetedRecallStore | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Deterministically sync companion memory notes into a project-isolated ``BudgetedRecallStore``."""
    target = store if store is not None else BudgetedRecallStore(recall_store_path(local))
    ws = project_id or local.project
    history = local.get("history")
    active = bool(history.get("active"))
    if target.is_workspace_opted_in(ws) != active:
        target.set_workspace_opt_in(ws, active)

    synced_ids: list[str] = []
    withdrawn_ids: list[str] = []
    forgotten_ids: list[str] = []
    current_uids: set[str] = set()

    for idx, item in enumerate(history.get("items", []), start=1):
        uid = str(item["id"])
        current_uids.add(uid)
        rev = int(item.get("revision", 1))
        eid = _companion_entry_id(uid, rev)
        existing = target.get_entry(eid)
        if existing is None:
            source_id = "local_index" if item.get("ref", {}).get("authority") == "local_index" else "owner"
            kind = _OUTCOME_TO_RECALL_KIND.get(str(item.get("outcome", "")), RecallKind.FINDING)
            tokens = [tok for tok in re.findall(r"[A-Za-z0-9_-]+", str(item.get("task", "")).lower()) if len(tok) >= 2]
            outcome_tag = str(item.get("outcome", "")).strip().lower()
            task_tags = tuple(dict.fromkeys([*tokens, *([outcome_tag] if outcome_tag else [])]))
            entry = create_recall_entry(
                entry_id=eid,
                workspace_id=ws,
                source_id=source_id,
                kind=kind,
                task_tags=task_tags,
                version_tag=str(item.get("evaluator", "")),
                summary=str(item["finding"]),
                optional_content=str(item.get("rationale", "")),
                evidence_ref=f"{_COMPANION_EVIDENCE_PREFIX}{key(item['ref'])}",
                created_ts=float(idx * 1000 + rev),
            )
            prev_id: str | None = None
            for prev_rev in range(rev - 1, 0, -1):
                candidate_id = _companion_entry_id(uid, prev_rev)
                prev_entry = target.get_entry(candidate_id)
                if prev_entry is not None and prev_entry.status != RecallStatus.FORGOTTEN.value:
                    prev_id = candidate_id
                    break
            if prev_id is not None:
                target.supersede(prev_id, entry)
            else:
                target.add_entry(entry)
            existing = entry

        if (item.get("excluded") or item.get("outcome") == "abandoned") and existing.status == RecallStatus.ACTIVE.value:
            target.withdraw(eid)
            withdrawn_ids.append(eid)
        synced_ids.append(eid)

    for existing_id, existing_status in _existing_companion_entries(target, ws):
        if _base_companion_uid(existing_id) not in current_uids and existing_status != RecallStatus.FORGOTTEN.value:
            target.forget_optional(existing_id)
            forgotten_ids.append(existing_id)

    return {
        "workspace_id": ws,
        "store_path": None if target.storage_path is None else str(target.storage_path),
        "workspace_opt_in": target.is_workspace_opted_in(ws),
        "synced_ids": synced_ids,
        "withdrawn_ids": withdrawn_ids,
        "forgotten_ids": forgotten_ids,
    }


def budgeted_recall(
    local: Local,
    query: str,
    *,
    role: str = "owner",
    evaluator: str = "",
    max_tokens: int = 512,
    max_bytes: int | None = None,
    permitted_sources: Sequence[str] | None = None,
    store: BudgetedRecallStore | None = None,
    project_id: str | None = None,
) -> RecallSelection:
    """Run permission-filtered ``BudgetedRecallStore`` selection over companion history."""
    target = store if store is not None else BudgetedRecallStore(recall_store_path(local))
    ws = project_id or local.project
    sync_to_budgeted_recall(local, store=target, project_id=ws)

    history = local.get("history")
    roles = set(history.get("roles", []))
    role_allowed = bool(history.get("active")) and role in roles
    sources = (
        tuple(permitted_sources)
        if permitted_sources is not None
        else (("owner", "local_index") if role == "owner" else ("owner",))
    )
    cleaned_query = str(query).strip()
    query_tokens = tuple(dict.fromkeys(tok for tok in re.findall(r"[A-Za-z0-9_-]+", cleaned_query.lower()) if len(tok) >= 2))
    effective_max_bytes = max_tokens * 4 if max_bytes is None else max_bytes

    return target.select(
        workspace_id=ws,
        task_id=cleaned_query or "default",
        permitted_sources=sources,
        max_bytes=effective_max_bytes,
        max_tokens=max_tokens,
        task_tags=query_tokens,
        version_tag=evaluator,
        recall_opt_in=role_allowed,
    )


def forget_in_budgeted_recall(
    local: Local,
    entry_id: str,
    *,
    store: BudgetedRecallStore | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Purge optional content for one project-scoped recall entry while preserving its audit receipt ID."""
    target = store if store is not None else BudgetedRecallStore(recall_store_path(local))
    ws = project_id or local.project
    existing = target.get_entry(entry_id)
    if existing is None:
        raise ValueError("note_missing")
    if existing.workspace_id != ws:
        raise ValueError("project_mismatch")
    forgotten = target.forget_optional(entry_id)
    return {
        "entry_id": forgotten.entry_id,
        "workspace_id": forgotten.workspace_id,
        "status": forgotten.status,
        "audit_receipt_id": forgotten.audit_receipt_id,
        "content_sha256": forgotten.content_sha256,
        "optional_content_purged": forgotten.optional_content is None and forgotten.summary == "",
    }
