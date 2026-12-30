"""Reviewed 'Keep with question' capture, undo, and staleness inspection (SUB-1709/1710/1910/1953).

Pins an exact comparison result, source excerpt, or Lean proof receipt together with the question's
tested assumptions, rationale, preserved verdict/relation, and open check — without mutating the
question's wording and without duplicating on idempotent retry.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from . import notebook_experiment_compare as exp_compare
from . import notebook_theory as theory
from .limits_python import LIMITS as PY_LIMITS
from .notebook_bridge_security import contains_host_home_path
from .notebook_evidence import (
    EvidenceError,
    EvidencePin,
    EvidenceRelation,
    EvidenceStatus,
    EvidenceStore,
    claim_digest,
    decision_relation,
)
from .notebook_lock import let_go
from .notebook_outline import OutlineError, block_metadata
from .notebook_path_scrub import json_passages
from .notebook_project import (
    Block,
    NotebookProject,
    Page,
    ProjectError,
    ProjectErrorCode,
    ProjectSnapshot,
    _read,
    _write,
    new_id,
)

__all__ = (
    "KEEP_RECORD_SCHEMA",
    "KeepKind",
    "KeepQuestionError",
    "KeepQuestionErrorCode",
    "KeepVerdict",
    "commit_keep",
    "inspect_question_keeps",
    "preview_keep",
    "undo_keep",
)

KEEP_RECORD_SCHEMA = "synth.keep-question-records.v1"
_KEEP_STORE_FILE = "keep-question-records.json"
_MAX_STORE_BYTES = PY_LIMITS.keep_store_bytes
_MAX_TEXT_LEN = PY_LIMITS.keep_text_chars
_MAX_KEEP_ITEMS = PY_LIMITS.keep_items
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")


class KeepQuestionErrorCode(StrEnum):
    INVALID_PARAMS = "invalid_keep_params"
    UNKNOWN_QUESTION = "unknown_question_block"
    NOT_A_QUESTION = "block_is_not_a_question"
    STALE_REVISION = "stale_project_revision"
    UNAPPROVED = "keep_approval_required"
    PRIVACY = "keep_privacy_leak"
    DUPLICATE_KEY = "duplicate_keep_request"
    UNKNOWN_ITEM = "unknown_kept_item"
    WITHDRAWN = "kept_item_withdrawn"
    ACCESS_DENIED = "handoff_access_denied"
    STALE_HANDOFF_DRAFT = "stale_handoff_draft"
    REVOKED_EXCERPT = "handoff_excerpt_revoked"
    UNSAFE_OWNER = "unsafe_owner"
    WRONG_PROJECT = "wrong_project"


class KeepQuestionError(ValueError):
    """Fail-closed typed refusal for Keep with question and cross-thread handoffs."""

    def __init__(self, code: KeepQuestionErrorCode, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class KeepKind(StrEnum):
    COMPARISON = "comparison"
    EXCERPT = "excerpt"
    PROOF_RECEIPT = "proof_receipt"


class KeepVerdict(StrEnum):
    KEEP = "keep"
    REJECT = "reject"
    INCONCLUSIVE = "inconclusive"
    FAILED_ATTEMPT = "failed_attempt"
    OPEN = "open"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _digest(value: Any) -> str:
    return _sha256(_json_bytes(value))


def _assert_no_machine_paths(value: Any) -> None:
    serialized = _json_bytes(value).decode("utf-8")
    if any(map(contains_host_home_path, json_passages(serialized))):
        raise KeepQuestionError(KeepQuestionErrorCode.PRIVACY, "payload contains local machine path")


def _require_text(value: Any, field: str, *, maximum: int = _MAX_TEXT_LEN, required: bool = True) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str) or "\x00" in value or len(value) > maximum:
        raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, f"invalid {field}")
    cleaned = value.strip()
    if required and not cleaned:
        raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, f"{field} is required")
    return cleaned


def _require_id(value: Any, field: str) -> str:
    cleaned = _require_text(value, field, maximum=128)
    if not _ID_RE.fullmatch(cleaned):
        raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, f"invalid {field}: {cleaned!r}")
    return cleaned


def _check_owner_and_project(
    project: NotebookProject, owner: Path, params: Mapping[str, Any]
) -> ProjectSnapshot:
    root = project.root.resolve()
    if (
        not owner.is_absolute()
        or owner.resolve() != owner
        or owner == root
        or owner.is_relative_to(root)
        or root.is_relative_to(owner)
    ):
        raise KeepQuestionError(KeepQuestionErrorCode.UNSAFE_OWNER, "invalid private owner directory")
    try:
        info = owner.lstat()
    except OSError as exc:
        raise KeepQuestionError(KeepQuestionErrorCode.UNSAFE_OWNER, "owner directory unavailable") from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077):
        raise KeepQuestionError(KeepQuestionErrorCode.UNSAFE_OWNER, "owner directory must be private 0700")
    snapshot = project.read()
    if params.get("project_id") is not None and params["project_id"] != snapshot.project_id:
        raise KeepQuestionError(KeepQuestionErrorCode.WRONG_PROJECT, "project_id mismatch")
    return snapshot


@contextmanager
def _owner_lock(owner: Path, *, exclusive: bool) -> Iterator[int]:
    fd = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield fd
    finally:
        let_go(fd)


def _read_store(dir_fd: int, filename: str, schema: str) -> dict[str, Any]:
    try:
        raw = _read(dir_fd, filename)
    except ProjectError as exc:
        if exc.code is ProjectErrorCode.MISSING:
            return {"schema": schema, "projects": {}}
        raise KeepQuestionError(KeepQuestionErrorCode.UNSAFE_OWNER, f"cannot read {filename}") from exc
    if len(raw) > _MAX_STORE_BYTES:
        raise KeepQuestionError(KeepQuestionErrorCode.UNSAFE_OWNER, f"{filename} exceeds size limit")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise KeepQuestionError(KeepQuestionErrorCode.UNSAFE_OWNER, f"corrupt {filename}") from exc
    if not isinstance(parsed, dict) or parsed.get("schema") != schema or not isinstance(parsed.get("projects"), dict):
        raise KeepQuestionError(KeepQuestionErrorCode.UNSAFE_OWNER, f"invalid schema in {filename}")
    return parsed


def _write_store(dir_fd: int, filename: str, payload: dict[str, Any]) -> None:
    encoded = _json_bytes(payload)
    if len(encoded) > _MAX_STORE_BYTES:
        raise KeepQuestionError(KeepQuestionErrorCode.UNSAFE_OWNER, f"{filename} exceeds size limit")
    try:
        _write(dir_fd, filename, encoded)
        persisted = _read(dir_fd, filename)
    except ProjectError as exc:
        raise KeepQuestionError(KeepQuestionErrorCode.UNSAFE_OWNER, f"cannot write {filename}") from exc
    if _sha256(persisted) != _sha256(encoded):
        raise KeepQuestionError(KeepQuestionErrorCode.UNSAFE_OWNER, f"readback digest mismatch for {filename}")


def _find_question(snapshot: ProjectSnapshot, block_id: str) -> tuple[Page, Block, dict[str, Any]]:
    located = next(((p, b) for p in snapshot.pages for b in p.blocks if b.id == block_id), None)
    if located is None:
        raise KeepQuestionError(KeepQuestionErrorCode.UNKNOWN_QUESTION, f"unknown question block: {block_id}")
    page, block = located
    try:
        meta = block_metadata(block)
    except OutlineError as exc:
        raise KeepQuestionError(KeepQuestionErrorCode.NOT_A_QUESTION, str(exc)) from exc
    question = meta.get("question")
    if not isinstance(question, dict):
        raise KeepQuestionError(
            KeepQuestionErrorCode.NOT_A_QUESTION, f"block {block_id} is not promoted as a question"
        )
    return page, block, question


def _question_assumptions(question_meta: Mapping[str, Any]) -> list[str]:
    raw = question_meta.get("assumptions")
    return [item.strip() for item in raw if isinstance(item, str) and item.strip()] if isinstance(raw, list) else []


def _assumption_diff(tested: Sequence[str], current: Sequence[str]) -> dict[str, list[str]]:
    tested_set, current_set = set(tested), set(current)
    return {
        "added": [item for item in current if item not in tested_set],
        "removed": [item for item in tested if item not in current_set],
        "unchanged": [item for item in current if item in tested_set],
    }


def _parse_verdict(raw: Any) -> tuple[KeepVerdict, EvidenceRelation]:
    if raw is None:
        verdict = KeepVerdict.INCONCLUSIVE
    elif isinstance(raw, str) and raw in tuple(KeepVerdict):
        verdict = KeepVerdict(raw)
    else:
        raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, f"unknown verdict: {raw!r}")
    try:
        relation = decision_relation(str(verdict))
    except EvidenceError as exc:
        raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, str(exc)) from exc
    return verdict, relation


def _resolve_comparison(
    project: NotebookProject,
    owner: Path,
    question_block_id: str,
    idempotency_key: str,
    verdict: KeepVerdict,
    author: str,
    reason: str,
    params: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    cmp_params: dict[str, Any] = {
        "block_id": question_block_id,
        # A maximum-length Keep key still fits the comparison journal after namespacing.
        "operation_id": "keep-question:" + _sha256(idempotency_key.encode("ascii")),
        "decision": "inconclusive" if verdict is KeepVerdict.OPEN else str(verdict),
        "author": author,
        "rationale": reason,
    }
    for key in (
        "source_path", "source_paths", "action_ids", "candidate_action_id",
        "selected_trial_ids", "only_regressions", "only_improvements",
        "only_ties", "min_abs_delta", "artifact_path",
    ):
        if params.get(key) is not None:
            cmp_params[key] = params[key]
    try:
        cmp_preview = exp_compare.handle(project, owner, "compare_pin_preview", cmp_params)
    except exp_compare.CompareError as exc:
        code = (
            KeepQuestionErrorCode.PRIVACY
            if exc.code is exp_compare.CompareErrorCode.PRIVACY
            else KeepQuestionErrorCode.INVALID_PARAMS
        )
        raise KeepQuestionError(code, str(exc)) from exc
    comparison = cmp_preview["comparison"]
    pinned_inputs = exp_compare.comparison_inputs(comparison)
    resolved = {
        "kind": str(KeepKind.COMPARISON),
        "source_path": cmp_preview["artifact_path"],
        "source_digest": cmp_preview["artifact_sha256"],
        "locator": f"compare:{comparison['selection_digest'][:16]}",
        "input_digests": pinned_inputs,
        "selection_digest": comparison["selection_digest"],
        "comparison_digest": comparison["comparison_digest"],
        "comparison_summary": comparison["summary"],
        "compare_approval_digest": cmp_preview["approval_digest"],
        "compare_params": cmp_params,
    }
    return resolved, {"comparison_preview": cmp_preview}


def _resolve_excerpt(store: EvidenceStore, params: Mapping[str, Any]) -> dict[str, Any]:
    source_path = _require_text(params.get("source_path"), "source_path", maximum=1024)
    locator = _require_text(params.get("locator"), "locator", maximum=512)
    excerpt = _require_text(params.get("excerpt"), "excerpt")
    raw_inputs = params.get("inputs", ())
    if not isinstance(raw_inputs, (list, tuple)) or any(not isinstance(x, str) or not x.strip() for x in raw_inputs):
        raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, "inputs must be relative path strings")
    try:
        measured = store.measure(source_path)
        if measured.data is None or excerpt.encode("utf-8") not in measured.data:
            raise KeepQuestionError(
                KeepQuestionErrorCode.INVALID_PARAMS, "excerpt must match the selected source"
            )
        input_digests = [(path, store.measure(path).digest) for path in raw_inputs]
    except EvidenceError as exc:
        raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, str(exc)) from exc
    return {
        "kind": str(KeepKind.EXCERPT),
        "source_path": source_path,
        "source_digest": measured.digest,
        "locator": locator,
        "excerpt": excerpt,
        "excerpt_sha256": _sha256(excerpt.encode("utf-8")),
        "input_digests": input_digests,
        "method": _require_text(params.get("method", "reviewed excerpt"), "method", maximum=256),
    }


def _resolve_proof_receipt(
    project: NotebookProject, owner: Path, params: Mapping[str, Any]
) -> dict[str, Any]:
    receipt_id = _require_text(params.get("receipt_id"), "receipt_id", maximum=128)
    try:
        record = theory.stored_check(project, owner, receipt_id)
    except theory.TheoryError as exc:
        raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, str(exc)) from exc
    preview = record.get("preview") or {}
    target = preview.get("target") or {}
    source_path = _require_text(target.get("file"), "proof_receipt.file", maximum=1024)
    decl_name = _require_text(target.get("name"), "proof_receipt.name", maximum=256)
    source_digest = _require_text(target.get("source_digest"), "proof_receipt.source_digest", maximum=64)
    check_status = _require_text(record.get("status"), "proof_receipt.status", maximum=64)
    src_digests = preview.get("source_digests") or {}
    return {
        "kind": str(KeepKind.PROOF_RECEIPT),
        "receipt_id": receipt_id,
        "source_path": source_path,
        "source_digest": source_digest,
        "locator": f"lean:{decl_name}",
        "declaration_name": decl_name,
        "check_status": check_status,
        "verified_statement": str(record.get("verified_statement") or target.get("statement") or ""),
        "axioms": list(record.get("axioms") or ()),
        "input_digests": sorted((path, digest) for path, digest in src_digests.items() if path != source_path),
    }


def _resolve_keep_inputs(
    project: NotebookProject,
    owner: Path,
    snapshot: ProjectSnapshot,
    params: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw_kind = params.get("kind")
    if not isinstance(raw_kind, str) or raw_kind not in tuple(KeepKind):
        raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, f"unknown keep kind: {raw_kind!r}")
    kind = KeepKind(raw_kind)
    question_block_id = _require_id(params.get("question_block_id"), "question_block_id")
    page, block, question_meta = _find_question(snapshot, question_block_id)
    if (exp_rev := params.get("expected_project_revision")) is not None and exp_rev != snapshot.revision:
        raise KeepQuestionError(KeepQuestionErrorCode.STALE_REVISION, "project changed since preview")
    verdict, relation = _parse_verdict(params.get("verdict"))
    reason = _require_text(params.get("reason"), "reason")
    author = _require_text(params.get("author"), "author", maximum=256)
    open_check = _require_text(params.get("open_check"), "open_check", required=False)
    idempotency_key = _require_id(params.get("idempotency_key"), "idempotency_key")
    tested_assumptions = _question_assumptions(question_meta)
    if (explicit := params.get("tested_assumptions")) is not None:
        if not isinstance(explicit, list) or not all(isinstance(x, str) and x.strip() for x in explicit):
            raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, "tested_assumptions must be non-empty strings")
        tested_assumptions = [x.strip() for x in explicit]
    extra: dict[str, Any] = {}
    if kind is KeepKind.COMPARISON:
        resolved, extra = _resolve_comparison(
            project, owner, question_block_id, idempotency_key, verdict, author, reason, params
        )
    elif kind is KeepKind.EXCERPT:
        resolved = _resolve_excerpt(EvidenceStore(project), params)
    else:
        resolved = _resolve_proof_receipt(project, owner, params)
    basis = {
        "schema": KEEP_RECORD_SCHEMA,
        "project_id": snapshot.project_id,
        "project_revision": snapshot.revision,
        "page_id": page.id,
        "question_block_id": question_block_id,
        "question_text_at_keep": block.text,
        "question_claim_digest": claim_digest(block),
        "tested_assumptions": tested_assumptions,
        "kind": str(kind),
        "verdict": str(verdict),
        "relation": str(relation),
        "reason": reason,
        "open_check": open_check,
        "author": author,
        "idempotency_key": idempotency_key,
        "source_path": resolved["source_path"],
        "source_digest": resolved["source_digest"],
        "locator": resolved["locator"],
        "input_digests": [list(pair) for pair in resolved["input_digests"]],
    }
    if "excerpt_sha256" in resolved:
        basis["excerpt_sha256"] = resolved["excerpt_sha256"]
        basis["method"] = resolved["method"]
    if "receipt_id" in resolved:
        # The same check ID can acquire a different outcome between preview and commit.
        basis["receipt_id"] = resolved["receipt_id"]
        basis["proof_receipt_digest"] = _digest(resolved)
    _assert_no_machine_paths(basis)
    return {**basis, "approval_digest": _digest(basis)}, {**resolved, **extra}


def preview_keep(project: NotebookProject, owner: Path, params: Mapping[str, Any]) -> dict[str, Any]:
    """Preview keeping an exact result, excerpt, or proof receipt with a Question block. Zero writes."""
    snapshot = _check_owner_and_project(project, owner, params)
    plan, resolved = _resolve_keep_inputs(project, owner, snapshot, params)
    return {
        "approval_digest": plan["approval_digest"],
        "requires_review": True,
        "plan": plan,
        "resolved": {k: v for k, v in resolved.items() if k not in {"compare_params", "comparison_preview"}},
    }


def _promote_evidence(
    project: NotebookProject,
    owner: Path,
    snapshot: ProjectSnapshot,
    plan: Mapping[str, Any],
    resolved: Mapping[str, Any],
) -> tuple[str, str]:
    kind, relation = KeepKind(plan["kind"]), EvidenceRelation(plan["relation"])
    if kind is KeepKind.COMPARISON:
        # Only the original journal operation may recover an interrupted Keep.
        cmp_params = {**resolved["compare_params"], "approval_digest": resolved["compare_approval_digest"]}
        try:
            pinned = exp_compare.handle(project, owner, "compare_pin", cmp_params)
        except (exp_compare.CompareError, EvidenceError) as exc:
            raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, str(exc)) from exc
        return pinned["evidence"]["evidence_id"], pinned["evidence"]["revision"]
    store = EvidenceStore(project)
    inputs = tuple(tuple(pair) for pair in resolved["input_digests"])
    try:
        pin = store.promote(
            plan["question_block_id"],
            source_path=plan["source_path"],
            locator=plan["locator"],
            author=plan["author"],
            method=resolved["method"] if kind is KeepKind.EXCERPT else "lean proof receipt",
            outcome=plan["reason"],
            kind="informal" if kind is KeepKind.EXCERPT else "formal",
            relation=relation,
            run_id="" if kind is KeepKind.EXCERPT else resolved["receipt_id"],
            decision=plan["verdict"],
            expected_source_digest=plan["source_digest"],
            expected_project_revision=snapshot.revision,
            inputs=tuple(path for path, _ in inputs),
            expected_inputs=inputs,
            idempotency_key=plan["idempotency_key"],
        )
    except EvidenceError as exc:
        raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, str(exc)) from exc
    return pin.evidence_id, pin.revision


def commit_keep(project: NotebookProject, owner: Path, params: Mapping[str, Any]) -> dict[str, Any]:
    """Commit a reviewed 'Keep with question' record and evidence pin. Retry-safe by idempotency_key."""
    snapshot = _check_owner_and_project(project, owner, params)
    approval_digest = params.get("approval_digest")
    if not isinstance(approval_digest, str) or not _SHA256_RE.fullmatch(approval_digest):
        raise KeepQuestionError(KeepQuestionErrorCode.UNAPPROVED, "valid approval_digest is required")
    idem_key = _require_id(params.get("idempotency_key"), "idempotency_key")

    with _owner_lock(owner, exclusive=True) as dir_fd:
        store_data = _read_store(dir_fd, _KEEP_STORE_FILE, KEEP_RECORD_SCHEMA)
        for existing in store_data["projects"].get(snapshot.project_id, []):
            if existing.get("idempotency_key") == idem_key:
                if existing.get("approval_digest") != approval_digest:
                    raise KeepQuestionError(
                        KeepQuestionErrorCode.DUPLICATE_KEY,
                        f"idempotency_key {idem_key!r} already used for a different keep approval",
                    )
                if existing["kind"] == KeepKind.COMPARISON:
                    store = EvidenceStore(project)
                    recorded = next(
                        (pin for pin in store.pins() if pin.revision == existing["evidence_revision"]), None
                    )
                    if recorded is None or recorded.evidence_id != existing["evidence_id"]:
                        raise KeepQuestionError(KeepQuestionErrorCode.STALE_REVISION, "comparison pin missing")
                    status = store.status(recorded)
                    if existing["withdrawn"] or status is EvidenceStatus.WITHDRAWN:
                        raise KeepQuestionError(KeepQuestionErrorCode.WITHDRAWN, "comparison pin withdrawn")
                    if status is not EvidenceStatus.CURRENT:
                        raise KeepQuestionError(KeepQuestionErrorCode.STALE_REVISION, f"comparison pin {status}")
                    current, _ = _resolve_keep_inputs(project, owner, snapshot, params)
                    if current["approval_digest"] != approval_digest:
                        raise KeepQuestionError(KeepQuestionErrorCode.UNAPPROVED, "comparison request changed")
                return {"keep": existing, "idempotent_replay": True}

        records = list(store_data["projects"].get(snapshot.project_id, []))
        if len(records) >= _MAX_KEEP_ITEMS:
            raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, "kept item limit reached")
        # Serialize evidence promotion with the idempotency lookup. A second
        # writer must observe the first receipt before creating another pin.
        plan, resolved = _resolve_keep_inputs(project, owner, snapshot, params)
        if plan["approval_digest"] != approval_digest:
            raise KeepQuestionError(
                KeepQuestionErrorCode.UNAPPROVED, "review current keep-with-question approval digest"
            )
        if project.read().revision != snapshot.revision:
            raise KeepQuestionError(KeepQuestionErrorCode.STALE_REVISION, "project changed during commit")

        evidence_id, evidence_revision = _promote_evidence(project, owner, snapshot, plan, resolved)
        kind = KeepKind(plan["kind"])
        record: dict[str, Any] = {
            "keep_id": f"keep-{new_id()}",
            **{k: plan[k] for k in (
                "schema", "project_id", "project_revision", "page_id", "question_block_id",
                "question_text_at_keep", "question_claim_digest", "tested_assumptions",
                "kind", "verdict", "relation", "reason", "open_check", "author",
                "idempotency_key", "approval_digest", "source_path", "source_digest",
                "locator", "input_digests",
            )},
            "evidence_id": evidence_id,
            "evidence_revision": evidence_revision,
            "created_at": _now(),
            "withdrawn": False,
            "withdrawn_at": None,
        }
        if kind is KeepKind.COMPARISON:
            for k in ("comparison_summary", "comparison_digest", "selection_digest"):
                record[k] = resolved[k]
        elif kind is KeepKind.EXCERPT:
            record["excerpt"], record["excerpt_sha256"] = resolved["excerpt"], resolved["excerpt_sha256"]
        else:
            for k in ("receipt_id", "declaration_name", "check_status", "verified_statement", "axioms"):
                record[k] = resolved[k]

        _assert_no_machine_paths(record)
        records.append(record)
        store_data["projects"][snapshot.project_id] = records
        _write_store(dir_fd, _KEEP_STORE_FILE, store_data)
    return {"keep": record, "idempotent_replay": False}


def undo_keep(project: NotebookProject, owner: Path, params: Mapping[str, Any]) -> dict[str, Any]:
    """Withdraw a kept link and its evidence pin without changing the question sentence or artifacts."""
    snapshot = _check_owner_and_project(project, owner, params)
    keep_id = _require_id(params.get("keep_id"), "keep_id")
    with _owner_lock(owner, exclusive=True) as dir_fd:
        store_data = _read_store(dir_fd, _KEEP_STORE_FILE, KEEP_RECORD_SCHEMA)
        records: list[dict[str, Any]] = list(store_data["projects"].get(snapshot.project_id, []))
        idx = next((i for i, rec in enumerate(records) if rec.get("keep_id") == keep_id), None)
        if idx is None:
            raise KeepQuestionError(KeepQuestionErrorCode.UNKNOWN_ITEM, f"unknown keep_id: {keep_id}")
        record = dict(records[idx])
        if record.get("withdrawn"):
            return {"keep": record, "already_withdrawn": True}
        evidence_store = EvidenceStore(project)
        latest = next((p for p in reversed(evidence_store.pins()) if p.evidence_id == record["evidence_id"]), None)
        if latest is not None and not latest.withdrawn:
            try:
                evidence_store.withdraw(latest.evidence_id, latest.revision)
            except EvidenceError as exc:
                raise KeepQuestionError(KeepQuestionErrorCode.WITHDRAWN, str(exc)) from exc
        record["withdrawn"], record["withdrawn_at"] = True, _now()
        records[idx] = record
        store_data["projects"][snapshot.project_id] = records
        _write_store(dir_fd, _KEEP_STORE_FILE, store_data)
    return {"keep": record, "already_withdrawn": False}


def _evaluate_keep_state(
    evidence_store: EvidenceStore,
    pins_by_rev: Mapping[str, EvidencePin],
    pins_by_id: Mapping[str, EvidencePin],
    current_block: Block,
    current_assumptions: Sequence[str],
    record: Mapping[str, Any],
) -> dict[str, Any]:
    pin = pins_by_rev.get(record["evidence_revision"])
    latest_pin = pins_by_id.get(record["evidence_id"])
    withdrawn = bool(record.get("withdrawn")) or (latest_pin is not None and latest_pin.withdrawn)
    ev_status = EvidenceStatus.MISSING if pin is None else evidence_store.status(pin)
    retained_bytes = None if pin is None else evidence_store.reopen(pin.revision)
    if withdrawn:
        ev_status = EvidenceStatus.WITHDRAWN

    tested = list(record.get("tested_assumptions", ()))
    diff = _assumption_diff(tested, current_assumptions)
    assumptions_changed = bool(diff["added"] or diff["removed"])
    question_text_changed = current_block.text != record["question_text_at_keep"]
    question_claim_changed = claim_digest(current_block) != record["question_claim_digest"]

    observed_digests: dict[str, str] = {}
    source_changed = source_missing = False
    try:
        source = record["source_path"]
        observed_digests[source] = evidence_store.measure(source).digest
        source_changed = observed_digests[source] != record["source_digest"]
    except EvidenceError:
        source_missing = True

    changed_inputs: list[str] = []
    missing_inputs: list[str] = []
    for path, expected_digest in record.get("input_digests", ()):
        try:
            observed_digests[path] = evidence_store.measure(path).digest
            if observed_digests[path] != expected_digest:
                changed_inputs.append(path)
        except EvidenceError:
            missing_inputs.append(path)

    staleness_reasons: list[str] = []
    if withdrawn:
        staleness_reasons.append("evidence_withdrawn")
    if assumptions_changed:
        staleness_reasons.append("assumptions_changed")
    if question_text_changed:
        staleness_reasons.append("question_text_changed")
    if source_missing:
        staleness_reasons.append("source_missing")
    elif source_changed:
        staleness_reasons.append("source_changed")
    if missing_inputs:
        staleness_reasons.append("inputs_missing")
    if changed_inputs:
        staleness_reasons.append("inputs_changed")
    if ev_status is EvidenceStatus.STALE and not staleness_reasons:
        staleness_reasons.append("evidence_stale")

    freshness = (
        "withdrawn" if withdrawn
        else "missing" if (source_missing or missing_inputs or ev_status is EvidenceStatus.MISSING)
        else "stale" if (staleness_reasons or question_claim_changed)
        else "current"
    )
    retained_sha256 = None if retained_bytes is None else _sha256(retained_bytes)
    extra = {
        k: record[k]
        for k in (
            "comparison_summary", "excerpt", "excerpt_sha256",
            "receipt_id", "declaration_name", "check_status", "verified_statement", "axioms",
        )
        if k in record
    }
    return {
        "keep_id": record["keep_id"],
        "kind": record["kind"],
        "verdict": record["verdict"],
        "relation": pin.relation if pin is not None else record["relation"],
        "reason": record["reason"],
        "open_check": record["open_check"],
        "author": record["author"],
        "evidence_id": record["evidence_id"],
        "evidence_revision": record["evidence_revision"],
        "evidence_status": ev_status.value,
        "freshness": freshness,
        "withdrawn": withdrawn,
        "tested_assumptions": tested,
        "current_assumptions": list(current_assumptions),
        "assumption_diff": diff,
        "question_text_at_keep": record["question_text_at_keep"],
        "question_text_changed": question_text_changed,
        "source_path": record["source_path"],
        "source_digest": record["source_digest"],
        "retained_sha256": retained_sha256,
        "retained_bytes_match": retained_sha256 == record["source_digest"],
        "locator": record["locator"],
        "input_digests": list(record.get("input_digests", ())),
        "observed_digests": observed_digests,
        "source_changed": source_changed,
        "changed_inputs": changed_inputs,
        "missing_inputs": missing_inputs,
        "staleness_reasons": staleness_reasons,
        "created_at": record["created_at"],
        **extra,
    }


def inspect_question_keeps(
    project: NotebookProject, owner: Path, params: Mapping[str, Any]
) -> dict[str, Any]:
    """Reopen and inspect all kept items for a Question block, including staleness & assumption diffs."""
    snapshot = _check_owner_and_project(project, owner, params)
    question_block_id = _require_id(params.get("question_block_id"), "question_block_id")
    include_withdrawn = params.get("include_withdrawn", False)
    if type(include_withdrawn) is not bool:
        raise KeepQuestionError(KeepQuestionErrorCode.INVALID_PARAMS, "include_withdrawn must be boolean")
    page, block, question_meta = _find_question(snapshot, question_block_id)
    current_assumptions = _question_assumptions(question_meta)

    with _owner_lock(owner, exclusive=False) as dir_fd:
        store_data = _read_store(dir_fd, _KEEP_STORE_FILE, KEEP_RECORD_SCHEMA)
        records = [
            rec for rec in store_data["projects"].get(snapshot.project_id, [])
            if rec.get("question_block_id") == question_block_id
        ]

    evidence_store = EvidenceStore(project)
    pins = evidence_store.pins()
    pins_by_rev = {pin.revision: pin for pin in pins}
    pins_by_id = {pin.evidence_id: pin for pin in pins}
    evaluated = [
        _evaluate_keep_state(evidence_store, pins_by_rev, pins_by_id, block, current_assumptions, rec)
        for rec in records
    ]
    visible = evaluated if include_withdrawn else [item for item in evaluated if not item["withdrawn"]]
    return {
        "schema": KEEP_RECORD_SCHEMA,
        "project_id": snapshot.project_id,
        "project_revision": snapshot.revision,
        "page_id": page.id,
        "question_block_id": question_block_id,
        "question_text": block.text,
        "question_claim_digest": claim_digest(block),
        "current_assumptions": current_assumptions,
        "item_count": len(visible),
        "stale_count": sum(1 for item in visible if item["freshness"] in {"stale", "missing"}),
        "items": visible,
    }
