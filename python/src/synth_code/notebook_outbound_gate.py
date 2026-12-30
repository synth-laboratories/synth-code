"""Outbound Byte-Diff Preview Gate and unified Local Store Studio RPC.

Words for a provider that the owner added, and passages from the This Mac store, first pass through
``preview_outbound`` (secret & host-path redaction + unified byte diff + canonical SHA-256),
explicit owner ``approve_outbound(preview_id, expected_sha256, reviewer)``, and fail-closed
``enforce_outbound_approval(payload_bytes, approval_id)`` verification before transmission.
"""

from __future__ import annotations

import difflib
import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import notebook_local_store as local_store
from .limits import LIMITS
from .notebook_bridge_security import contains_host_home_path
from .notebook_lock import let_go
from .notebook_path_scrub import scrub_machine_paths
from .notebook_project import NotebookProject, ProjectError, _read, _write, new_id
from .redact import Masked
from .secret_fields import HIDDEN, REMOVED, FieldSecret, field_secrets, replaced, without_secrets

__all__ = (
    "GATE_FILE", "GATE_SCHEMA", "MAX_PAYLOAD_BYTES", "MAX_PREVIEW_RECORDS", "OWNER", "OutboundGateError",
    "approve_outbound", "approve_turn", "deny_outbound", "enforce_outbound_approval", "handle",
    "list_outbound", "preview_outbound", "scan_and_scrub",
    "scrub_messages", "turn_payload",
)

GATE_FILE, GATE_SCHEMA = "outbound-gate.json", "synth.outbound-gate.v1"
# The purpose of a turn in Ask, and the name of the only person who approves.
TURN_PURPOSE, OWNER = "ask", "Owner"
MAX_GATE_BYTES, MAX_PAYLOAD_BYTES, MAX_PREVIEW_RECORDS = 4 * 1024 * 1024, 512 * 1024, 256
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_TILDE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])~/[^\s\"'<>)\],;]+")


class OutboundGateError(ValueError):
    """Fail-closed typed error for outbound byte-diff preview and approval checks."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code, self.detail = code, detail
        super().__init__(f"{code}: {detail}" if detail else code)


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_owner(owner: Path) -> Path:
    if not owner.is_absolute() or owner.resolve() != owner:
        raise OutboundGateError("unsafe_owner", "canonical absolute owner path required")
    try:
        info = owner.lstat()
    except OSError as exc:
        raise OutboundGateError("unsafe_owner", "owner directory unavailable") from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077):
        raise OutboundGateError("unsafe_owner", "owner directory must be private 0700")
    return owner


def _require_str(value: Any, name: str, *, max_len: int = 256) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_len or "\x00" in value:
        raise OutboundGateError("outbound_invalid_request", f"invalid {name}")
    return value.strip()


def _left_in(payload: bytes | str, keep: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    """What is still secret in PAYLOAD. Read from its words: JSON writes a line end as a letter, which hides a key."""
    if isinstance(payload, (bytes, bytearray)) and len(payload) > MAX_PAYLOAD_BYTES:
        raise OutboundGateError("outbound_payload_too_large", "outbound payload exceeds limit")
    document = json.loads(payload)
    if not isinstance(document, dict):
        raise TypeError("outbound payload must be a JSON object")
    meta_words = [document["provider"], document["model"], document["purpose"]]
    passage_words = [part for passage in document["passages"] for part in (passage["path"], passage["text"])]
    if not all(isinstance(word, str) for word in (*meta_words, *passage_words)):
        raise TypeError("outbound payload fields must be strings")
    meta_text = "\n\n".join(meta_words)
    text = "\n\n".join((*meta_words, *passage_words))
    _, findings = _shapes_removed(text)
    if contains_host_home_path(text) or _TILDE_PATH_RE.search(text):
        findings.append({"kind": "host_path", "count": 1})
    meta_named = list(field_secrets(meta_text))
    passage_named = [item for item in field_secrets("\n\n".join(passage_words)) if item.id not in keep]
    if meta_named or passage_named:
        findings.append({"kind": "secret_assignment", "count": len(meta_named) + len(passage_named)})
    return findings


def _shapes_removed(text: str) -> tuple[str, list[dict[str, Any]]]:
    """TEXT without what looks like a key, whatever stands before it."""
    masked = Masked(text)
    found = masked.hide_shapes("[redacted:{}]")
    return masked.text, [{"kind": str(kind), "count": count} for kind, count in found.items()]


def _scrubbed(
    text: str, *, project_root: Path | None, private_roots: tuple[Path, ...], keep: frozenset[str],
) -> tuple[str, list[dict[str, Any]], list[FieldSecret]]:
    cleaned, findings = _shapes_removed(text)
    path_scrubbed = scrub_machine_paths(cleaned, project_root=project_root, private_roots=private_roots)
    if path_scrubbed != cleaned or contains_host_home_path(cleaned):
        findings.append({"kind": "host_path", "count": 1})
    cleaned, named = replaced(path_scrubbed, REMOVED, keep)
    if named:
        findings.append({"kind": "secret_assignment", "count": len(named)})
    return cleaned, findings, named


def scan_and_scrub(
    text: str, *, project_root: Path | None = None, private_roots: tuple[Path, ...] = (), keep: frozenset[str] = frozenset(),
) -> tuple[str, list[dict[str, Any]]]:
    """Redact secrets and machine paths; return ``(scrubbed_text, findings)``. KEEP are values that the owner lets go."""
    cleaned, findings, _ = _scrubbed(text, project_root=project_root, private_roots=private_roots, keep=keep)
    return cleaned, findings


def _hidden(text: str) -> str:
    """TEXT with a mark in place of each secret. The gate file never holds a secret."""
    return without_secrets(text, HIDDEN)


def _normalize_passages(raw_passages: Sequence[Any]) -> list[dict[str, str]]:
    if not isinstance(raw_passages, (list, tuple)) or not raw_passages:
        raise OutboundGateError("outbound_invalid_request", "passages must be non-empty list")
    normalized: list[dict[str, str]] = []
    for item in raw_passages:
        if isinstance(item, str):
            path, text = "", item
        elif isinstance(item, Mapping) and isinstance(item.get("text"), str):
            path, text = str(item.get("path", "") or ""), item["text"]
        else:
            raise OutboundGateError("outbound_invalid_request", "invalid passage item")
        if "\x00" in text or "\x00" in path:
            raise OutboundGateError("outbound_invalid_request", "null byte in passage")
        normalized.append({"path": path, "text": text})
    return normalized


def _canonical_payload_text(provider: str, model: str, purpose: str, passages: list[dict[str, str]]) -> str:
    return json.dumps(
        {"provider": provider, "model": model, "purpose": purpose, "passages": passages},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    )


def _unified_diff(raw_text: str, scrubbed_text: str) -> str:
    return "".join(difflib.unified_diff(
        raw_text.splitlines(keepends=True), scrubbed_text.splitlines(keepends=True),
        fromfile="raw", tofile="outbound", n=2,
    ))


def _default_store() -> dict[str, Any]:
    return {"schema": GATE_SCHEMA, "records": []}


def _validate_store(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("schema") != GATE_SCHEMA:
        raise OutboundGateError("outbound_corrupt_store", "unexpected gate store schema")
    records = payload.get("records")
    if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
        raise OutboundGateError("outbound_corrupt_store", "invalid gate records")
    return payload


def _read_store(dir_fd: int) -> dict[str, Any]:
    try:
        raw = _read(dir_fd, GATE_FILE)
    except ProjectError as exc:
        if exc.code.value == "missing_project":
            return _default_store()
        raise OutboundGateError("outbound_storage_error", GATE_FILE) from exc
    if len(raw) > MAX_GATE_BYTES:
        raise OutboundGateError("outbound_storage_limit", GATE_FILE)
    try:
        return _validate_store(json.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise OutboundGateError("outbound_corrupt_store", GATE_FILE) from exc


def _write_store_verified(dir_fd: int, store: dict[str, Any]) -> None:
    _validate_store(store)
    if len(store["records"]) > MAX_PREVIEW_RECORDS:
        store["records"] = store["records"][-MAX_PREVIEW_RECORDS:]
    encoded = json.dumps(store, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(encoded) > MAX_GATE_BYTES:
        raise OutboundGateError("outbound_storage_limit", GATE_FILE)
    try:
        _write(dir_fd, GATE_FILE, encoded)
        persisted = _read(dir_fd, GATE_FILE)
    except ProjectError as exc:
        raise OutboundGateError("outbound_storage_error", GATE_FILE) from exc
    if hashlib.sha256(persisted).hexdigest() != hashlib.sha256(encoded).hexdigest():
        raise OutboundGateError("outbound_storage_error", "gate store readback mismatch")


@contextmanager
def _owner_lock(owner: Path, *, exclusive: bool) -> Iterator[int]:
    _validate_owner(owner)
    fd = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield fd
    finally:
        let_go(fd)


def preview_outbound(
    project: NotebookProject,
    owner: Path,
    *,
    provider: str,
    model: str,
    purpose: str,
    passages: Sequence[Any],
    apply_redactions: bool = True,
    keep: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Scan passages for secrets/paths, compute unified byte-diff and SHA-256, and queue pending approval."""
    _validate_owner(owner)
    raw_provider = _require_str(provider, "provider")
    raw_model = _require_str(model, "model")
    raw_purpose = _require_str(purpose, "purpose", max_len=512)
    clean_provider, f_provider = scan_and_scrub(raw_provider, project_root=project.root, private_roots=(owner,))
    clean_model, f_model = scan_and_scrub(raw_model, project_root=project.root, private_roots=(owner,))
    clean_purpose, f_purpose = scan_and_scrub(raw_purpose, project_root=project.root, private_roots=(owner,))
    raw_passages = _normalize_passages(passages)
    snapshot = project.read()

    scrubbed_passages, all_findings, raw_lines, scrubbed_lines = [], [*f_provider, *f_model, *f_purpose], [], []
    for entry in raw_passages:
        s_text, f_text = scan_and_scrub(entry["text"], project_root=project.root, private_roots=(owner,), keep=keep)
        s_path, f_path = scan_and_scrub(entry["path"], project_root=project.root, private_roots=(owner,))
        all_findings.extend(f_text)
        all_findings.extend(f_path)
        scrubbed_passages.append({"path": s_path, "text": s_text})
        raw_lines.append(_hidden(f"[{entry['path']}]\n{entry['text']}" if entry["path"] else entry["text"]))
        scrubbed_lines.append(_hidden(f"[{s_path}]\n{s_text}" if s_path else s_text))

    raw_joined, scrubbed_joined = "\n\n".join(raw_lines), "\n\n".join(scrubbed_lines)
    outbound_provider = clean_provider if apply_redactions else raw_provider
    outbound_model = clean_model if apply_redactions else raw_model
    outbound_purpose = clean_purpose if apply_redactions else raw_purpose
    outbound_passages = scrubbed_passages if apply_redactions else raw_passages
    outbound_payload = _canonical_payload_text(outbound_provider, outbound_model, outbound_purpose, outbound_passages)
    outbound_bytes = outbound_payload.encode("utf-8")
    if len(outbound_bytes) > MAX_PAYLOAD_BYTES:
        raise OutboundGateError("outbound_payload_too_large", "outbound payload exceeds limit")

    raw_bytes = _canonical_payload_text(raw_provider, raw_model, raw_purpose, raw_passages).encode("utf-8")
    remaining_findings = _left_in(outbound_payload, keep)
    stored_provider, stored_model, stored_purpose = (
        _hidden(outbound_provider), _hidden(outbound_model), _hidden(outbound_purpose),
    )
    stored_payload = _canonical_payload_text(stored_provider, stored_model, stored_purpose, [
        {"path": _hidden(passage["path"]), "text": _hidden(passage["text"])} for passage in outbound_passages])
    record: dict[str, Any] = {
        "preview_id": new_id(), "approval_id": None, "project_id": snapshot.project_id, "status": "pending",
        "provider": stored_provider, "model": stored_model, "purpose": stored_purpose,
        "passage_count": len(outbound_passages), "raw_bytes_len": len(raw_bytes),
        "payload_bytes_len": len(outbound_bytes), "raw_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "payload_sha256": hashlib.sha256(outbound_bytes).hexdigest(),
        "redactions_required": bool(all_findings) or (scrubbed_joined != raw_joined) or (
            (clean_provider, clean_model, clean_purpose) != (raw_provider, raw_model, raw_purpose)
        ),
        "redactions_applied": bool(apply_redactions), "kept_by_owner": bool(keep), "unredacted_secrets_remaining": bool(remaining_findings),
        "findings": all_findings, "remaining_findings": remaining_findings,
        "byte_diff": _unified_diff(raw_joined, scrubbed_joined), "scrubbed_payload": stored_payload,
        "created_at": _now_iso(), "reviewer": None, "decided_at": None, "deny_reason": None,
        "revoked": False, "consumed": False, "consumed_at": None,
    }
    with _owner_lock(owner, exclusive=True) as dir_fd:
        store = _read_store(dir_fd)
        store["records"].append(record)
        _write_store_verified(dir_fd, store)
    return dict(record)


def approve_outbound(
    owner: Path, preview_id: str, expected_sha256: str, reviewer: str, *, project_id: str | None = None
) -> dict[str, Any]:
    """Approve an exact previewed SHA-256 payload; fails closed on digest mismatch or unredacted secrets."""
    pid, sha, who = _require_str(preview_id, "preview_id"), _require_str(expected_sha256, "expected_sha256"), _require_str(reviewer, "reviewer")
    if not _SHA256_RE.fullmatch(sha):
        raise OutboundGateError("outbound_sha_mismatch", "expected 64-char hex sha256")
    with _owner_lock(owner, exclusive=True) as dir_fd:
        store = _read_store(dir_fd)
        target = next((rec for rec in store["records"] if rec.get("preview_id") == pid), None)
        if target is None or (project_id is not None and target.get("project_id") != project_id):
            raise OutboundGateError("outbound_preview_not_found", pid)
        if target.get("status") != "pending":
            raise OutboundGateError("outbound_already_decided", str(target.get("status")))
        if target.get("payload_sha256") != sha:
            raise OutboundGateError("outbound_sha_mismatch", "expected_sha256 does not match preview")
        if target.get("unredacted_secrets_remaining") or _left_in(target["scrubbed_payload"]):
            raise OutboundGateError("outbound_unredacted_secrets", "unredacted secrets remain")
        target.update({"status": "approved", "approval_id": new_id(), "reviewer": who, "decided_at": _now_iso()})
        _write_store_verified(dir_fd, store)
        return dict(target)


def scrub_messages(
    messages: Sequence[Mapping[str, Any]], *, project_root: Path, owner: Path, keep: frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """The messages of a turn as they may leave this Mac, and the words that only a field name made secret.

    The owner reviews both, and can let such words go as they were written: their ids then come back in KEEP.
    """
    cleaned, removed = [], {}
    for message in messages:
        text, _, named = _scrubbed(message["content"], project_root=project_root, private_roots=(owner,), keep=keep)
        cleaned.append({**message, "content": text})
        removed.update({item.id: {"id": item.id, "name": item.name, "text": item.text} for item in named})
    return cleaned, list(removed.values())


def turn_payload(provider: str, model: str, messages: Sequence[Mapping[str, Any]]) -> bytes:
    """The bytes that one approval of a turn covers."""
    return _canonical_payload_text(provider, model, TURN_PURPOSE, _turn_passages(messages)).encode()


def _turn_passages(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    return [{"path": str(message["role"]), "text": str(message["content"])} for message in messages]


def approve_turn(
    project: NotebookProject, owner: Path, *, provider: str, model: str, messages: Sequence[Mapping[str, Any]],
    keep: frozenset[str] = frozenset(),
) -> str:
    """Record that the owner sent this reviewed turn. Only the owner's own Send may call it."""
    record = preview_outbound(project, owner, provider=provider, model=model, purpose=TURN_PURPOSE,
                              passages=_turn_passages(messages), keep=keep)
    expected = hashlib.sha256(turn_payload(provider, model, messages)).hexdigest()
    return str(approve_outbound(owner, record["preview_id"], expected, OWNER)["approval_id"])


def deny_outbound(
    owner: Path, preview_id: str, reviewer: str, *, reason: str = "", project_id: str | None = None
) -> dict[str, Any]:
    """Deny or revoke an outbound preview so it can never be transmitted."""
    pid, who = _require_str(preview_id, "preview_id"), _require_str(reviewer, "reviewer")
    clean_reason = reason.strip()[:LIMITS.notebook_outbound_reason_chars_max] if isinstance(reason, str) else ""
    with _owner_lock(owner, exclusive=True) as dir_fd:
        store = _read_store(dir_fd)
        target = next((rec for rec in store["records"] if rec.get("preview_id") == pid), None)
        if target is None or (project_id is not None and target.get("project_id") != project_id):
            raise OutboundGateError("outbound_preview_not_found", pid)
        target.update({"status": "denied", "revoked": True, "reviewer": who, "deny_reason": clean_reason, "decided_at": _now_iso()})
        _write_store_verified(dir_fd, store)
        return dict(target)


def enforce_outbound_approval(
    owner: Path, payload_bytes: bytes, approval_id: str | None, *, project_id: str | None = None, consume: bool = True
) -> dict[str, Any]:
    """Fail-closed outbound send guard: requires a valid, unrevoked, unused approval for exact bytes."""
    if not isinstance(payload_bytes, (bytes, bytearray)) or not payload_bytes:
        raise OutboundGateError("outbound_unapproved", "empty payload")
    if len(payload_bytes) > MAX_PAYLOAD_BYTES:
        raise OutboundGateError("outbound_payload_too_large", "outbound payload exceeds limit")
    if not isinstance(approval_id, str) or not approval_id.strip():
        raise OutboundGateError("outbound_unapproved", "missing approval_id")
    actual_sha = hashlib.sha256(bytes(payload_bytes)).hexdigest()
    try:
        left = _left_in(bytes(payload_bytes))
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise OutboundGateError("outbound_unapproved", "not a payload of this gate") from exc
    with _owner_lock(owner, exclusive=True) as dir_fd:
        store = _read_store(dir_fd)
        target = next((r for r in store["records"] if r.get("approval_id") == approval_id.strip()), None)
        if (
            target is None
            or (project_id is not None and target.get("project_id") != project_id)
            or target.get("status") != "approved"
            or target.get("revoked") is True
            or target.get("consumed") is True
            or target.get("payload_sha256") != actual_sha
        ):
            if left:
                raise OutboundGateError("outbound_unredacted_secrets", "outbound payload contains secrets or host paths")
            raise OutboundGateError("outbound_unapproved", "invalid, revoked, consumed, or mismatched approval")
        # The approval is for these exact bytes, so the only words of a secret's field in them are those the owner let go.
        if left and not (target.get("kept_by_owner") is True and {item["kind"] for item in left} == {"secret_assignment"}):
            raise OutboundGateError("outbound_unredacted_secrets", "outbound payload contains secrets or host paths")
        if consume:
            target["consumed"] = True
            target["consumed_at"] = _now_iso()
            if target["purpose"] == TURN_PURPOSE:
                # The thread keeps the words of a turn.
                target["scrubbed_payload"] = target["byte_diff"] = ""
            _write_store_verified(dir_fd, store)
        return {
            "approved": True, "approval_id": target["approval_id"], "preview_id": target["preview_id"],
            "payload_sha256": actual_sha, "provider": target["provider"], "model": target["model"],
            "reviewer": target["reviewer"], "consumed": target["consumed"], "consumed_at": target["consumed_at"],
        }


def list_outbound(project: NotebookProject, owner: Path) -> dict[str, Any]:
    """Return outbound preview and approval records for ``project`` (newest first)."""
    snapshot = project.read()
    with _owner_lock(owner, exclusive=False) as dir_fd:
        store = _read_store(dir_fd)
    records = [dict(r) for r in reversed(store["records"]) if r.get("project_id") == snapshot.project_id]
    return {
        "previews": records,
        "pending_count": sum(1 for r in records if r.get("status") == "pending"),
        "approved_count": sum(1 for r in records if r.get("status") == "approved"),
        "denied_count": sum(1 for r in records if r.get("status") == "denied"),
        "network": False,
    }


def handle(project: NotebookProject, owner: Path, action: str, params: dict[str, Any]) -> dict[str, Any]:
    """Studio RPC handler for ``local_store/*``."""
    snapshot = project.read()
    if action == "status":
        st, ob = local_store.store_status(project, owner), list_outbound(project, owner)
        return {**st, "outbound_pending_count": ob["pending_count"], "outbound_approved_count": ob["approved_count"]}
    if action == "include":
        return local_store.include_entry(project, owner, params.get("path", ""), exclude=params.get("exclude"))
    if action == "remove":
        return local_store.remove_entry(project, owner, params.get("path", ""))
    if action == "rebuild":
        return local_store.rebuild_index(project, owner)
    if action == "search":
        return local_store.fast_search(project, owner, params.get("query", ""), limit=params.get("limit", 20))
    if action == "verify_deep":
        return local_store.verify_local_deep_answer(
            project, owner, answer=params.get("answer", ""), citations=params.get("citations", ()),
            abstained=params.get("abstained", False), endpoint_url=params.get("endpoint_url"),
        )
    if action == "preview_outbound":
        return preview_outbound(
            project, owner, provider=params.get("provider", ""), model=params.get("model", ""),
            purpose=params.get("purpose", ""), passages=params.get("passages", ()),
            apply_redactions=bool(params.get("apply_redactions", True)),
        )
    if action == "deny_outbound":
        return deny_outbound(
            owner, params.get("preview_id", ""), OWNER,
            reason=params.get("reason", ""), project_id=snapshot.project_id,
        )
    if action == "list_outbound":
        return list_outbound(project, owner)
    raise OutboundGateError("unknown_local_store_action", action)
