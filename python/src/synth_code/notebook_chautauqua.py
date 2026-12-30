"""Chautauqua Lite (local): formal statement locking, adversarial checks, and dependency floor.

A lock and a check cover the statement in full: its text and every project definition that it names.
The owner's lock and check mutations stay inside the private `0700` owner directory; delegated agents hold read-only access
through scoped grants.
"""

from __future__ import annotations

import difflib
import fcntl
import hashlib
import json
import os
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from synth_code.notebook_chautauqua_floor import (
    FloorState,
)
from synth_code.notebook_chautauqua_floor import (
    weakest_dependency_floor as _compute_floor,
)
from synth_code.notebook_lean_statement import FullStatement, statement_in_full
from synth_code.notebook_lock import let_go
from synth_code.notebook_person import recorded_name
from synth_code.notebook_project import NotebookProject, ProjectSnapshot, _read, _write
from synth_code.notebook_theory_source import TheoryError, locate, read_sources

from .limits import LIMITS

__all__ = (
    "AdversarialKind",
    "AdversarialOutcome",
    "AdversarialRollup",
    "FloorState",
    "LockAction",
    "LockState",
    "chautauqua_summary",
    "drifted_locks",
    "enforce_statement_lock",
    "evaluate_adversarial",
    "evaluate_lock",
    "handle_chautauqua",
    "lock_statement",
    "record_adversarial",
    "statement_diff",
    "statement_digest",
    "unlock_statement",
    "weakest_dependency_floor",
)

_LOCKS_FILE = "chautauqua-locks.json"
_CHECKS_FILE = "chautauqua-checks.json"
_DIGEST_PATTERN = re.compile(r"^[a-f0-9]{64}\Z")
_MAX_RECORDS = LIMITS.notebook_theory_max_receipts
_MAX_RATIONALE_CHARS = LIMITS.notebook_chautauqua_rationale_chars_max


class LockState(StrEnum):
    UNLOCKED = "unlocked"
    LOCKED_CURRENT = "locked_current"
    LOCKED_UNSURE = "locked_unsure"
    LOCKED_DRIFTED = "locked_drifted"
    LOCKED_MISSING = "locked_missing"


class LockAction(StrEnum):
    LOCKED = "locked"
    UNLOCKED = "unlocked"
    REFUSED = "refused"


class AdversarialKind(StrEnum):
    NON_DEGENERATE_WITNESS = "non_degenerate_witness"
    SMALL_CASES = "small_cases"
    DROPPED_HYPOTHESIS = "dropped_hypothesis"
    PLANTED_ERROR = "planted_error"


class AdversarialOutcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"


class AdversarialRollup(StrEnum):
    UNCHECKED = "unchecked"
    PASSED = "passed"
    FAILED = "failed"
    STALE = "stale"
    INCONCLUSIVE = "inconclusive"


def statement_digest(statement: str) -> str:
    """Canonical SHA-256 of a Lean statement (collapsing insignificant whitespace runs)."""
    if not isinstance(statement, str) or not statement.strip():
        raise TheoryError("statement must be non-empty")
    digest = hashlib.sha256(" ".join(statement.split()).encode("utf-8")).hexdigest()
    assert _DIGEST_PATTERN.fullmatch(digest)
    return digest


def statement_diff(locked_statement: str, current_statement: str) -> str:
    """Unified line diff between locked and live theorem statements."""
    return "".join(
        difflib.unified_diff(
            locked_statement.splitlines(keepends=True),
            current_statement.splitlines(keepends=True),
            fromfile="locked",
            tofile="current",
            n=2,
        )
    )


def _around_diff(lock: Mapping[str, Any], current: FullStatement) -> str | None:
    """What changed around the statement since the lock. None: a lock of an older version did not keep that text."""
    if lock.get("around_sha256") == current.around:
        return ""
    before = lock.get("around")
    return statement_diff(before, current.around_text) if isinstance(before, str) else None


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def _require_string(params: Mapping[str, Any], key: str, *, max_length: int | None = None) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value.strip():
        raise TheoryError(f"missing {key}")
    cleaned = value.strip()
    if max_length is not None and len(cleaned) > max_length:
        raise TheoryError(f"{key} exceeds length limit")
    return cleaned


def _validate_store_shape(filename: str, payload: dict[str, Any]) -> None:
    if filename == _LOCKS_FILE and (
        not isinstance(payload.get("locks"), dict) or not isinstance(payload.get("history"), list)
    ):
        raise TheoryError(f"invalid chautauqua store {filename}")
    if filename == _CHECKS_FILE and not isinstance(payload.get("records"), list):
        raise TheoryError(f"invalid chautauqua store {filename}")


def _load_store(
    descriptor: int, owner: Path, filename: str, default: dict[str, Any]
) -> dict[str, Any]:
    if not (owner / filename).is_file():
        return json.loads(json.dumps(default))
    try:
        parsed = json.loads(_read(descriptor, filename))
    except json.JSONDecodeError as exc:
        raise TheoryError(f"corrupt chautauqua store {filename}") from exc
    if not isinstance(parsed, dict):
        raise TheoryError(f"invalid chautauqua store {filename}")
    _validate_store_shape(filename, parsed)
    return parsed


def _write_verified_store(descriptor: int, filename: str, payload: dict[str, Any]) -> None:
    _validate_store_shape(filename, payload)
    _write(descriptor, filename, _json_bytes(payload))
    persisted = json.loads(_read(descriptor, filename))
    assert isinstance(persisted, dict)
    _validate_store_shape(filename, persisted)


def _read_store_shared(owner: Path, filename: str, default: dict[str, Any]) -> dict[str, Any]:
    descriptor = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        return _load_store(descriptor, owner, filename, default)
    finally:
        let_go(descriptor)


def _live_declaration(
    project: NotebookProject, file: str, name: str
) -> tuple[FullStatement | None, str | None]:
    """Read the live statement in full and the source digest, returning (None, None) when missing or unreadable."""
    try:
        declaration = locate(file, read_sources(project.root, file, [])[file], name)
        return statement_in_full(project.root, file, name), declaration.source_digest
    except (TheoryError, OSError):
        return None, None


def _lock_key(project_id: str, file: str, name: str) -> str:
    return f"{project_id}\0{file}\0{name}"


def _active_locks(owner: Path, project_id: str) -> dict[tuple[str, str], dict[str, Any]]:
    store = _read_store_shared(owner, _LOCKS_FILE, {"locks": {}, "history": []})
    return {
        (entry["file"], entry["name"]): entry
        for entry in store["locks"].values()
        if isinstance(entry, dict)
        and entry.get("project_id") == project_id
        and entry.get("active") is True
        and isinstance(entry.get("file"), str)
        and isinstance(entry.get("name"), str)
    }


def _project_adversarial(owner: Path, project_id: str) -> list[dict[str, Any]]:
    store = _read_store_shared(owner, _CHECKS_FILE, {"records": []})
    return [
        record
        for record in store["records"]
        if isinstance(record, dict) and record.get("project_id") == project_id
    ]


def evaluate_lock(
    lock: Mapping[str, Any] | None,
    *,
    current: FullStatement | None,
    current_source_digest: str | None,
) -> dict[str, Any]:
    """Compare a stored statement lock with the live source.

    Unsure: the statement and its definitions read the same, and text around them that can change their meaning does not.
    """
    if lock is None or lock.get("active") is not True:
        return {
            "state": LockState.UNLOCKED.value,
            "locked": False,
            "drifted": False,
            "lock_id": None,
            "statement_sha256": None,
            "current_statement_sha256": (
                statement_digest(current.text) if current else None
            ),
            "around_sha256": current.around if current else None,
            "around_diff": "",
            "locked_statement": None,
            "statement_diff": "",
            "locked_by": None,
            "rationale": None,
            "locked_at": None,
            "source_changed": False,
        }
    locked_sha256 = str(lock["statement_sha256"])
    locked_statement = str(lock["statement"])
    if current is None:
        return {
            "state": LockState.LOCKED_MISSING.value,
            "locked": True,
            "drifted": True,
            "lock_id": lock.get("lock_id"),
            "statement_sha256": locked_sha256,
            "current_statement_sha256": None,
            "around_sha256": None,
            "around_diff": "",
            "locked_statement": locked_statement,
            "statement_diff": "",
            "locked_by": lock.get("locked_by"),
            "rationale": lock.get("rationale"),
            "locked_at": lock.get("locked_at"),
            "source_changed": True,
        }
    live_sha256 = statement_digest(current.text)
    drifted = live_sha256 != locked_sha256
    same_around = lock.get("around_sha256") == current.around
    return {
        "state": (LockState.LOCKED_DRIFTED if drifted else LockState.LOCKED_CURRENT if same_around
                  else LockState.LOCKED_UNSURE).value,
        "locked": True,
        "drifted": drifted,
        "lock_id": lock.get("lock_id"),
        "statement_sha256": locked_sha256,
        "current_statement_sha256": live_sha256,
        "around_sha256": current.around,
        "around_diff": _around_diff(lock, current),
        "locked_statement": locked_statement,
        "statement_diff": statement_diff(locked_statement, current.text) if drifted else "",
        "locked_by": lock.get("locked_by"),
        "rationale": lock.get("rationale"),
        "locked_at": lock.get("locked_at"),
        "source_changed": bool(
            current_source_digest is not None
            and lock.get("source_digest") != current_source_digest
        ),
    }


def enforce_statement_lock(
    project: NotebookProject, owner: Path, *, file: str, name: str
) -> dict[str, Any]:
    """Fail closed if an active statement lock drifted or its surrounding context changed."""
    lock = _active_locks(owner, project.read().project_id).get((file, name))
    if lock is None:
        return evaluate_lock(None, current=None, current_source_digest=None)
    statement, _ = _live_declaration(project, file, name)
    status = evaluate_lock(lock, current=statement, current_source_digest=None)
    if status["drifted"]:
        raise TheoryError(
            f"locked statement drifted for {name}; unlock explicitly before checking or pinning"
        )
    if status["state"] != LockState.LOCKED_CURRENT.value:
        raise TheoryError(
            f"locked statement context changed ({status['state']}) for {name}; "
            f"re-lock or unlock explicitly before checking or pinning"
        )
    return status


def drifted_locks(project: NotebookProject, owner: Path) -> list[dict[str, Any]]:
    """Return every active Chautauqua Lite lock whose live statement drifted or vanished on disk."""
    project_id = project.read().project_id
    drifted: list[dict[str, Any]] = []
    for (file, name), lock in sorted(_active_locks(owner, project_id).items()):
        live_statement, live_digest = _live_declaration(project, file, name)
        status = evaluate_lock(
            lock, current=live_statement, current_source_digest=live_digest
        )
        if status["drifted"]:
            drifted.append({"file": file, "name": name, **status})
    return drifted


def _locate_checked_declaration(
    project: NotebookProject, params: Mapping[str, Any], kind_label: str
) -> tuple[FullStatement, str]:
    """The statement in full, and the digest of its file."""
    file = _require_string(params, "file")
    name = _require_string(params, "name")
    declaration = locate(file, read_sources(project.root, file, [])[file], name)
    if declaration.kind not in {"theorem", "lemma"}:
        raise TheoryError(f"{kind_label} requires a theorem or lemma")
    if (
        "expected_source_digest" in params
        and params["expected_source_digest"] != declaration.source_digest
    ):
        raise TheoryError("file changed since declaration selection")
    if "expected_statement" in params and params["expected_statement"] != declaration.statement:
        raise TheoryError("statement changed since selection")
    full = statement_in_full(project.root, file, name)
    if full is None:
        raise TheoryError("missing declaration")
    return full, declaration.source_digest


def _without_around_text(entry: Mapping[str, Any]) -> dict[str, Any]:
    """ENTRY with the digest of the text around the statement, and without that text."""
    return {key: value for key, value in entry.items() if key != "around"}


def lock_statement(
    project: NotebookProject, owner: Path, params: Mapping[str, Any]
) -> dict[str, Any]:
    """Lock a theorem or lemma statement by canonical SHA-256.

    AGAIN renews a lock that is not certain. The owner sends `expected_around_sha256`, the digest of the text that was shown;
    when it is not the text of now, the lock stays as it is and the answer says what changed.
    """
    author = recorded_name(params.get("author"))
    rationale = params.get("rationale", "")
    if not isinstance(rationale, str) or len(rationale.strip()) > _MAX_RATIONALE_CHARS:
        raise TheoryError("invalid rationale")
    block_id = params.get("block_id")
    if block_id is not None and (not isinstance(block_id, str) or not block_id.strip()):
        raise TheoryError("invalid block_id")
    full, source_digest = _locate_checked_declaration(project, params, "statement lock")
    file = _require_string(params, "file")
    name = _require_string(params, "name")
    project_id = project.read().project_id
    statement_sha256 = statement_digest(full.text)
    key = _lock_key(project_id, file, name)

    descriptor = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        store = _load_store(descriptor, owner, _LOCKS_FILE, {"locks": {}, "history": []})
        locks, history = store["locks"], store["history"]
        existing = locks.get(key)
        if isinstance(existing, dict) and existing.get("active") is True:
            same = existing.get("statement_sha256") == statement_sha256
            # The owner looked at a lock that is not certain: the text around the statement changed, the statement did not.
            again = (same and params.get("again") is True and existing.get("around_sha256") != full.around
                     and params.get("expected_around_sha256") == full.around)
            if same and not again:
                return evaluate_lock(
                    existing,
                    current=full,
                    current_source_digest=source_digest,
                )
            if not same:
                raise TheoryError(
                    f"statement already locked to a different statement for {name}; unlock explicitly first"
                )
        now = datetime.now(UTC).isoformat()
        lock_id = hashlib.sha256(
            _json_bytes([project_id, file, name, statement_sha256, now])
        ).hexdigest()[:16]
        entry = {
            "lock_id": lock_id,
            "project_id": project_id,
            "file": file,
            "name": name,
            "statement": full.text,
            "statement_sha256": statement_sha256,
            "around_sha256": full.around,
            "around": full.around_text,
            "source_digest": source_digest,
            "block_id": block_id,
            "locked_by": author,
            "rationale": rationale.strip(),
            "locked_at": now,
            "active": True,
        }
        locks[key] = entry
        history.append({"event": "locked", **_without_around_text(entry)})
        if len(history) > _MAX_RECORDS:
            store["history"] = history[-_MAX_RECORDS:]
        _write_verified_store(descriptor, _LOCKS_FILE, store)
        return evaluate_lock(
            entry,
            current=full,
            current_source_digest=source_digest,
        )
    finally:
        let_go(descriptor)


def unlock_statement(
    project: NotebookProject, owner: Path, params: Mapping[str, Any]
) -> dict[str, Any]:
    """Explicitly unlock a locked statement with required rationale and lock hash."""
    file = _require_string(params, "file")
    name = _require_string(params, "name")
    author = recorded_name(params.get("author"))
    rationale = _require_string(params, "rationale", max_length=_MAX_RATIONALE_CHARS)
    expected_sha256 = _require_string(params, "expected_statement_sha256")
    if not _DIGEST_PATTERN.fullmatch(expected_sha256):
        raise TheoryError("invalid expected_statement_sha256")

    project_id = project.read().project_id
    key = _lock_key(project_id, file, name)
    descriptor = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        store = _load_store(descriptor, owner, _LOCKS_FILE, {"locks": {}, "history": []})
        locks, history = store["locks"], store["history"]
        existing = locks.get(key)
        if not isinstance(existing, dict) or existing.get("active") is not True:
            raise TheoryError(f"no active statement lock for {name}")
        if existing.get("statement_sha256") != expected_sha256:
            raise TheoryError("statement lock hash mismatch")
        updated = {
            **_without_around_text(existing),
            "active": False,
            "unlocked_by": author,
            "unlock_rationale": rationale,
            "unlocked_at": datetime.now(UTC).isoformat(),
        }
        locks[key] = updated
        history.append({"event": "unlocked", **updated})
        if len(history) > _MAX_RECORDS:
            store["history"] = history[-_MAX_RECORDS:]
        _write_verified_store(descriptor, _LOCKS_FILE, store)
    finally:
        let_go(descriptor)

    live_statement, live_digest = _live_declaration(project, file, name)
    return evaluate_lock(None, current=live_statement, current_source_digest=live_digest)


def record_adversarial(
    project: NotebookProject, owner: Path, params: Mapping[str, Any]
) -> dict[str, Any]:
    """Record a typed definition-fidelity / adversarial check bound to exact statement and source."""
    raw_kind = _require_string(params, "kind")
    raw_outcome = _require_string(params, "outcome")
    try:
        kind = AdversarialKind(raw_kind)
    except ValueError as exc:
        raise TheoryError(f"unknown adversarial check kind {raw_kind!r}") from exc
    try:
        outcome = AdversarialOutcome(raw_outcome)
    except ValueError as exc:
        raise TheoryError(f"unknown adversarial check outcome {raw_outcome!r}") from exc
    author = recorded_name(params.get("author"))
    rationale = _require_string(params, "rationale", max_length=_MAX_RATIONALE_CHARS)
    witness_file = params.get("witness_file")
    if witness_file is not None and (not isinstance(witness_file, str) or not witness_file.strip()):
        raise TheoryError("invalid witness_file")
    witness_line = params.get("witness_line")
    if witness_line is not None and (type(witness_line) is not int or witness_line < 1):
        raise TheoryError("invalid witness_line")
    receipt_id = params.get("receipt_id")
    if receipt_id is not None and (
        not isinstance(receipt_id, str) or not _DIGEST_PATTERN.fullmatch(receipt_id)
    ):
        raise TheoryError("invalid receipt_id")

    full, source_digest = _locate_checked_declaration(project, params, "adversarial check")
    file = _require_string(params, "file")
    name = _require_string(params, "name")
    project_id = project.read().project_id
    statement_sha256 = statement_digest(full.text)
    now = datetime.now(UTC).isoformat()
    check_id = hashlib.sha256(
        _json_bytes([project_id, file, name, kind.value, outcome.value, statement_sha256, now])
    ).hexdigest()[:16]
    entry = {
        "check_id": check_id,
        "project_id": project_id,
        "file": file,
        "name": name,
        "kind": kind.value,
        "outcome": outcome.value,
        "statement_sha256": statement_sha256,
        "around_sha256": full.around,
        "source_digest": source_digest,
        "receipt_id": receipt_id,
        "witness_file": witness_file.strip() if isinstance(witness_file, str) else None,
        "witness_line": witness_line,
        "author": author,
        "rationale": rationale,
        "recorded_at": now,
    }
    descriptor = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        store = _load_store(descriptor, owner, _CHECKS_FILE, {"records": []})
        records = store["records"]
        records.append(entry)
        if len(records) > _MAX_RECORDS:
            store["records"] = records[-_MAX_RECORDS:]
        _write_verified_store(descriptor, _CHECKS_FILE, store)
        return entry
    finally:
        let_go(descriptor)


def evaluate_adversarial(
    records: list[dict[str, Any]],
    *,
    file: str,
    name: str,
    current: FullStatement | None,
    current_source_digest: str | None,
) -> dict[str, Any]:
    """Summarize latest adversarial check per kind, marking checks stale on any source/statement edit."""
    matching = [
        record for record in records if record.get("file") == file and record.get("name") == name
    ]
    by_kind: dict[str, dict[str, Any]] = {}
    fresh_passed: list[str] = []
    fresh_failed: list[str] = []
    fresh_inconclusive: list[str] = []
    stale_kinds: list[str] = []

    for kind in AdversarialKind:
        kind_records = [record for record in matching if record.get("kind") == kind]
        if not kind_records:
            by_kind[kind.value] = {
                "kind": kind.value,
                "status": AdversarialRollup.UNCHECKED.value,
                "outcome": None,
                "fresh": False,
                "record": None,
            }
            continue
        latest = max(kind_records, key=lambda item: str(item.get("recorded_at") or ""))
        fresh = bool(
            current is not None
            and current_source_digest is not None
            and latest.get("statement_sha256") == statement_digest(current.text)
            and latest.get("around_sha256") == current.around
            and latest.get("source_digest") == current_source_digest
        )
        raw_outcome = latest.get("outcome")
        try:
            outcome = AdversarialOutcome(raw_outcome)
        except ValueError as exc:
            raise TheoryError(f"invalid stored adversarial outcome {raw_outcome!r}") from exc
        if not fresh:
            status = AdversarialRollup.STALE
            stale_kinds.append(kind.value)
        elif outcome is AdversarialOutcome.PASSED:
            status = AdversarialRollup.PASSED
            fresh_passed.append(kind.value)
        elif outcome is AdversarialOutcome.FAILED:
            status = AdversarialRollup.FAILED
            fresh_failed.append(kind.value)
        else:
            status = AdversarialRollup.INCONCLUSIVE
            fresh_inconclusive.append(kind.value)
        by_kind[kind.value] = {
            "kind": kind.value,
            "status": status.value,
            "outcome": outcome.value,
            "fresh": fresh,
            "record": latest,
        }

    if fresh_failed:
        rollup = AdversarialRollup.FAILED
    elif fresh_passed:
        rollup = AdversarialRollup.PASSED
    elif fresh_inconclusive:
        rollup = AdversarialRollup.INCONCLUSIVE
    elif stale_kinds:
        rollup = AdversarialRollup.STALE
    else:
        rollup = AdversarialRollup.UNCHECKED
    return {
        "state": rollup.value,
        "kinds": by_kind,
        "fresh_passed_kinds": fresh_passed,
        "failed_kinds": fresh_failed,
        "stale_kinds": stale_kinds,
        "total_records": len(matching),
    }


def weakest_dependency_floor(
    project: NotebookProject,
    owner: Path,
    snapshot: ProjectSnapshot,
    receipts: list[dict[str, Any]],
    *,
    file: str,
    name: str,
    block_id: str | None = None,
    graph: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute the weakest epistemic state across a declaration's full transitive dependency cone."""
    return _compute_floor(
        project,
        snapshot,
        receipts,
        file=file,
        name=name,
        locks=_active_locks(owner, snapshot.project_id),
        adversarial_records=_project_adversarial(owner, snapshot.project_id),
        evaluate_lock_fn=evaluate_lock,
        evaluate_adversarial_fn=evaluate_adversarial,
        block_id=block_id,
        graph=graph,
    )


def chautauqua_summary(
    project: NotebookProject,
    owner: Path,
    snapshot: ProjectSnapshot,
    receipts: list[dict[str, Any]],
    *,
    file: str,
    name: str,
    block_id: str | None = None,
    graph: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Combined Chautauqua Lite state (statement lock + adversarial checks + dependency floor)."""
    live_statement, live_digest = _live_declaration(project, file, name)
    locks = _active_locks(owner, snapshot.project_id)
    adversarial_records = _project_adversarial(owner, snapshot.project_id)
    lock_info = evaluate_lock(
        locks.get((file, name)),
        current=live_statement,
        current_source_digest=live_digest,
    )
    adversarial_info = evaluate_adversarial(
        adversarial_records,
        file=file,
        name=name,
        current=live_statement,
        current_source_digest=live_digest,
    )
    floor = _compute_floor(
        project,
        snapshot,
        receipts,
        file=file,
        name=name,
        locks=locks,
        adversarial_records=adversarial_records,
        evaluate_lock_fn=evaluate_lock,
        evaluate_adversarial_fn=evaluate_adversarial,
        block_id=block_id,
        graph=graph,
    )
    from synth_code.notebook_chautauqua_doppio import doppio_summary

    return {
        "service": "chautauqua-lite",
        "file": file,
        "name": name,
        "statement_lock": lock_info,
        "adversarial": adversarial_info,
        "floor": floor,
        "doppio": doppio_summary(project, owner, file=file, name=name),
    }


def handle_chautauqua(
    project: NotebookProject,
    owner: Path,
    receipts: list[dict[str, Any]],
    action: str,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    """Dispatch Chautauqua Lite statement-lock, adversarial-check, Doppio, and summary actions."""
    if action in {"doppio_status", "doppio_configure", "doppio_check", "doppio_receipts"}:
        from synth_code.notebook_chautauqua_doppio import handle_doppio

        return handle_doppio(project, owner, action, params)
    file = _require_string(params, "file")
    name = _require_string(params, "name")
    block_id = params.get("block_id") if isinstance(params.get("block_id"), str) else None
    if action == "lock_statement":
        lock_info = lock_statement(project, owner, params)
        summary = chautauqua_summary(
            project, owner, project.read(), receipts, file=file, name=name, block_id=block_id
        )
        # Nobody locks what is not certain: the old lock stands, and the answer shows what changed.
        done = LockAction.REFUSED if lock_info["state"] == LockState.LOCKED_UNSURE else LockAction.LOCKED
        return {**summary, "lock_action": done.value, "statement_lock": lock_info}
    if action == "unlock_statement":
        lock_info = unlock_statement(project, owner, params)
        summary = chautauqua_summary(
            project, owner, project.read(), receipts, file=file, name=name, block_id=block_id
        )
        return {**summary, "lock_action": LockAction.UNLOCKED.value, "statement_lock": lock_info}
    if action == "record_adversarial":
        recorded = record_adversarial(project, owner, params)
        summary = chautauqua_summary(
            project, owner, project.read(), receipts, file=file, name=name, block_id=block_id
        )
        return {**summary, "recorded": recorded}
    if action == "chautauqua_summary":
        return chautauqua_summary(
            project, owner, project.read(), receipts, file=file, name=name, block_id=block_id
        )
    raise TheoryError(f"unknown chautauqua action {action!r}")
