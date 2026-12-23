"""Accountless-safe local Notebook to Swarms Investigation brief & reattach bridge (SUB-990).

Turns one local notebook research question and explicitly approved relative attachments into
a versioned, offline-inspectable Swarms investigation brief (matching W8-4/W8-7
``customer_commission`` schemas) without uploading unapproved notebook files, and persists
durable investigation receipts in ``.synth-evidence/`` without mutating researcher prose.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any

from .credential_files import project_credential
from .limits import LIMITS
from .notebook_bridge_security import RESUMABLE_INVESTIGATION_STATUSES as _RESUMABLE_STATUSES
from .notebook_bridge_security import VALID_INVESTIGATION_STATUSES as _VALID_INVESTIGATION_STATUSES
from .notebook_bridge_security import (
    contains_host_home_path,
    is_env_offline,
    map_investigation_status_to_v2,
    map_swarms_audience_to_v2,
    validate_https_origin,
)
from .notebook_lock import let_go
from .notebook_project import (
    NotebookProject,
    ProjectError,
    ProjectErrorCode,
    _open_root,
    _read,
    _write,
)

__all__ = [
    "AUTHORITY_CLASS_CUSTOMER_COMMISSION",
    "DEFAULT_MAX_BRANCHES",
    "DEFAULT_MAX_WALL_SECONDS",
    "INVESTIGATION_BRIEF_SCHEMA",
    "INVESTIGATION_RECEIPTS_SCHEMA",
    "MAX_ATTACHMENTS",
    "MAX_ATTACHMENT_BYTES",
    "MAX_BUDGET_CAP_USD",
    "MAX_QUESTION_BYTES",
    "ApprovedAttachment",
    "BranchSummaryEntry",
    "InvestigationAudience",
    "InvestigationBrief",
    "InvestigationReceipt",
    "StopCriteria",
    "SwarmsBridgeError",
    "SwarmsBridgeRefusalCode",
    "attach_investigation_receipt",
    "dispatch_investigation_brief",
    "list_investigation_receipts",
    "load_investigation_receipt",
    "prepare_investigation_brief",
    "reattach_status_payload",
]

INVESTIGATION_BRIEF_SCHEMA = "synth.investigation-brief.v1"
INVESTIGATION_RECEIPTS_SCHEMA = "synth.notebook-investigations.v1"
AUTHORITY_CLASS_CUSTOMER_COMMISSION = "customer_commission"
_EVIDENCE_DIR = ".synth-evidence"
_RECEIPTS_LEDGER = "swarms-investigations.json"

MAX_ATTACHMENTS = LIMITS.notebook_swarms_bridge_max_attachments
MAX_ATTACHMENT_BYTES = LIMITS.notebook_swarms_bridge_max_attachment_bytes
MAX_QUESTION_BYTES = LIMITS.notebook_swarms_bridge_max_question_bytes
MAX_BUDGET_CAP_USD = Decimal("500.00")
DEFAULT_MAX_WALL_SECONDS = LIMITS.notebook_swarms_bridge_default_max_wall_seconds
DEFAULT_MAX_BRANCHES = LIMITS.notebook_swarms_bridge_default_max_branches
MAX_RECEIPTS = LIMITS.notebook_swarms_bridge_max_receipts

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_RESERVED_TOP_DIRS = frozenset({".synth-notebook", ".synth-evidence", ".git"})
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")


class InvestigationAudience(StrEnum):
    """Output audience fence for Swarms investigations (v1 + Wave 3 v2)."""

    PRIVATE = "private"
    PUBLIC = "public"
    PUBLIC_REVIEWED = "public_reviewed"
    INTERNAL = "internal"

    def to_v2_audience(self) -> str:
        return map_swarms_audience_to_v2(self.value)


class SwarmsBridgeRefusalCode(StrEnum):
    """Typed fail-closed refusal codes for the Notebook Swarms bridge."""

    UNAPPROVED_ATTACHMENT_REFUSED = "swarms_bridge_unapproved_attachment_refused"
    OFFLINE_REFUSED = "swarms_bridge_offline_refused"
    BRIEF_INVALID = "swarms_bridge_brief_invalid"
    RECEIPT_INVALID = "swarms_bridge_receipt_invalid"
    NOT_FOUND = "swarms_bridge_not_found"
    HOST_PATH_REFUSED = "swarms_bridge_host_path_refused"
    STORAGE_ERROR = "swarms_bridge_storage_error"


class SwarmsBridgeError(ValueError):
    """Typed refusal raised by the Notebook Swarms bridge without silent fallback."""

    def __init__(self, code: SwarmsBridgeRefusalCode, detail: str) -> None:
        self.code = code
        super().__init__(f"{code.value}: {detail}")


@dataclass(frozen=True, slots=True)
class ApprovedAttachment:
    """Explicitly approved project-relative file pinned by SHA-256 digest."""

    relative_path: str
    sha256: str
    byte_length: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "relative_path": self.relative_path,
            "sha256": self.sha256,
            "byte_length": self.byte_length,
        }


@dataclass(frozen=True, slots=True)
class StopCriteria:
    """Bounded stop rules embedded in every versioned investigation brief."""

    max_budget_usd: str
    max_wall_seconds: int = DEFAULT_MAX_WALL_SECONDS
    max_branches: int = DEFAULT_MAX_BRANCHES
    stop_on_conclusive_evidence: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_budget_usd": self.max_budget_usd,
            "max_wall_seconds": self.max_wall_seconds,
            "max_branches": self.max_branches,
            "stop_on_conclusive_evidence": self.stop_on_conclusive_evidence,
        }


@dataclass(frozen=True, slots=True)
class InvestigationBrief:
    """Versioned, offline-inspectable Swarms investigation brief matching W8-4/W8-7 schemas."""

    schema: str
    brief_id: str
    brief_digest_sha256: str
    authority_class: str
    output_audience: InvestigationAudience
    reuse_prohibited: bool
    project_id: str
    project_revision: str
    question_block_id: str
    question_text: str
    question_digest_sha256: str
    budget_cap_usd: str
    currency: str
    stop_criteria: StopCriteria
    attachments: tuple[ApprovedAttachment, ...]
    created_at: str
    notebook_uploaded: bool = False
    offline_inspectable: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "brief_id": self.brief_id,
            "brief_digest_sha256": self.brief_digest_sha256,
            "authority_class": self.authority_class,
            "output_audience": self.output_audience.value,
            "reuse_prohibited": self.reuse_prohibited,
            "project_id": self.project_id,
            "project_revision": self.project_revision,
            "question_block_id": self.question_block_id,
            "question_text": self.question_text,
            "question_digest_sha256": self.question_digest_sha256,
            "budget_cap_usd": self.budget_cap_usd,
            "currency": self.currency,
            "stop_criteria": self.stop_criteria.to_dict(),
            "attachments": [att.to_dict() for att in self.attachments],
            "created_at": self.created_at,
            "notebook_uploaded": self.notebook_uploaded,
            "offline_inspectable": self.offline_inspectable,
        }


@dataclass(frozen=True, slots=True)
class BranchSummaryEntry:
    """Summary of one investigation branch stored in a local reattach receipt."""

    branch_id: str
    approach: str
    status: str
    run_id: str | None = None
    outcome: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "branch_id": self.branch_id,
            "approach": self.approach,
            "status": self.status,
        }
        if self.run_id is not None:
            payload["run_id"] = self.run_id
        if self.outcome is not None:
            payload["outcome"] = self.outcome
        return payload


@dataclass(frozen=True, slots=True)
class InvestigationReceipt:
    """Durable investigation link stored in ``.synth-evidence/`` for close/reopen reattach."""

    investigation_id: str
    project_id: str
    project_revision: str
    authority_class: str
    output_audience: InvestigationAudience
    run_ids: tuple[str, ...]
    branch_summary: tuple[BranchSummaryEntry, ...]
    status: str
    brief_id: str | None
    brief_digest_sha256: str | None
    question_block_id: str | None
    budget_cap_usd: str | None
    attached_at: str
    updated_at: str
    revision_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "investigation_id": self.investigation_id, "project_id": self.project_id,
            "project_revision": self.project_revision, "authority_class": self.authority_class,
            "output_audience": self.output_audience.value, "run_ids": list(self.run_ids),
            "branch_summary": [entry.to_dict() for entry in self.branch_summary],
            "status": self.status, "v2_status": map_investigation_status_to_v2(self.status),
            "brief_id": self.brief_id, "brief_digest_sha256": self.brief_digest_sha256,
            "question_block_id": self.question_block_id, "budget_cap_usd": self.budget_cap_usd,
            "attached_at": self.attached_at, "updated_at": self.updated_at,
            "revision_count": self.revision_count,
        }


def _refuse(code: SwarmsBridgeRefusalCode, detail: str) -> SwarmsBridgeError:
    return SwarmsBridgeError(code, detail)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _reject_host_home_path(field: str, value: str) -> None:
    if contains_host_home_path(value):
        raise _refuse(
            SwarmsBridgeRefusalCode.HOST_PATH_REFUSED,
            f"{field} contains a local host user path and is refused",
        )


def _coerce_audience(audience: str | InvestigationAudience) -> InvestigationAudience:
    if isinstance(audience, InvestigationAudience):
        return audience
    if not isinstance(audience, str):
        raise _refuse(SwarmsBridgeRefusalCode.BRIEF_INVALID, "audience must be 'private' or 'public'")
    try:
        return InvestigationAudience(audience.strip().lower())
    except ValueError as exc:
        raise _refuse(
            SwarmsBridgeRefusalCode.BRIEF_INVALID,
            f"unsupported audience {audience!r}; expected 'private' or 'public'",
        ) from exc


def _normalize_budget_usd(budget_cap_usd: str | float | Decimal) -> str:
    if isinstance(budget_cap_usd, bool):
        raise _refuse(SwarmsBridgeRefusalCode.BRIEF_INVALID, "budget_cap_usd must be a positive USD amount")
    try:
        amount = Decimal(str(budget_cap_usd).strip())
    except (InvalidOperation, ValueError) as exc:
        raise _refuse(SwarmsBridgeRefusalCode.BRIEF_INVALID, f"invalid budget_cap_usd: {budget_cap_usd!r}") from exc
    if not amount.is_finite() or amount <= Decimal(0) or amount > MAX_BUDGET_CAP_USD:
        raise _refuse(SwarmsBridgeRefusalCode.BRIEF_INVALID, f"budget_cap_usd must be > 0 and <= {MAX_BUDGET_CAP_USD}")
    return f"{amount.quantize(Decimal('0.01'))}"


def _read_approved_attachment(project: NotebookProject, raw_path: str) -> ApprovedAttachment:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise _refuse(
            SwarmsBridgeRefusalCode.UNAPPROVED_ATTACHMENT_REFUSED,
            "Attachment path must be a non-empty relative path",
        )
    cleaned = raw_path.strip()
    _reject_host_home_path("attachment_path", cleaned)
    if "\\" in cleaned or "\x00" in cleaned:
        raise _refuse(
            SwarmsBridgeRefusalCode.UNAPPROVED_ATTACHMENT_REFUSED,
            f"Attachment path {cleaned!r} contains disallowed separators or control bytes",
        )
    posix = PurePosixPath(cleaned)
    if posix.is_absolute():
        raise _refuse(
            SwarmsBridgeRefusalCode.UNAPPROVED_ATTACHMENT_REFUSED,
            f"Absolute attachment path {cleaned!r} is refused; use project-relative paths only",
        )
    parts = posix.parts
    if not parts or any(part in {".", "..", ""} for part in parts):
        raise _refuse(
            SwarmsBridgeRefusalCode.UNAPPROVED_ATTACHMENT_REFUSED,
            f"Attachment path {cleaned!r} contains traversal segments",
        )
    if parts[0] in _RESERVED_TOP_DIRS:
        raise _refuse(
            SwarmsBridgeRefusalCode.UNAPPROVED_ATTACHMENT_REFUSED,
            f"Attachment path {cleaned!r} targets private notebook metadata",
        )
    if project_credential(project.notebook_root, cleaned) is not None:
        raise _refuse(SwarmsBridgeRefusalCode.UNAPPROVED_ATTACHMENT_REFUSED, "Attachment is a credential file")

    normalized = posix.as_posix()
    try:
        with _open_root(project.notebook_root) as root_fd:
            parent_fd = os.dup(root_fd)
            try:
                for segment in parts[:-1]:
                    next_fd = os.open(segment, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
                    os.close(parent_fd)
                    parent_fd = next_fd
                file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
            finally:
                os.close(parent_fd)
            with os.fdopen(file_fd, "rb") as stream:
                meta = os.fstat(stream.fileno())
                if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                    raise _refuse(
                        SwarmsBridgeRefusalCode.UNAPPROVED_ATTACHMENT_REFUSED,
                        f"Attachment {normalized!r} must be a regular non-linked file inside project",
                    )
                data = stream.read(MAX_ATTACHMENT_BYTES + 1)
    except SwarmsBridgeError:
        raise
    except (OSError, ProjectError) as exc:
        raise _refuse(
            SwarmsBridgeRefusalCode.UNAPPROVED_ATTACHMENT_REFUSED,
            f"Attachment {normalized!r} could not be opened safely inside project root",
        ) from exc

    if len(data) > MAX_ATTACHMENT_BYTES:
        raise _refuse(
            SwarmsBridgeRefusalCode.UNAPPROVED_ATTACHMENT_REFUSED,
            f"Attachment {normalized!r} exceeds {MAX_ATTACHMENT_BYTES} bytes",
        )
    return ApprovedAttachment(relative_path=normalized, sha256=_sha256(data), byte_length=len(data))


def prepare_investigation_brief(
    project: NotebookProject,
    question_block_id: str,
    selected_attachment_paths: Sequence[str],
    budget_cap_usd: str | float | Decimal,
    audience: str | InvestigationAudience = "private",
    *,
    max_wall_seconds: int = DEFAULT_MAX_WALL_SECONDS,
    max_branches: int = DEFAULT_MAX_BRANCHES,
    stop_on_conclusive_evidence: bool = True,
) -> InvestigationBrief:
    """Build a versioned, offline-inspectable Swarms investigation brief from one question block.

    Pins ONLY explicitly approved project-relative attachment files by SHA-256 and never
    reads or uploads unapproved files from the notebook directory.
    """
    if not isinstance(question_block_id, str) or not question_block_id.strip():
        raise _refuse(SwarmsBridgeRefusalCode.BRIEF_INVALID, "question_block_id must be a non-empty string")
    block_id = question_block_id.strip()
    out_audience = _coerce_audience(audience)
    budget_str = _normalize_budget_usd(budget_cap_usd)
    if type(max_wall_seconds) is not int or not (60 <= max_wall_seconds <= 86400):
        raise _refuse(SwarmsBridgeRefusalCode.BRIEF_INVALID, "max_wall_seconds must be an integer in 60..86400")
    if type(max_branches) is not int or not (1 <= max_branches <= 16):
        raise _refuse(SwarmsBridgeRefusalCode.BRIEF_INVALID, "max_branches must be an integer in 1..16")

    snapshot = project.read()
    blocks = {b.id: b for page in snapshot.pages for b in page.blocks}
    question_block = blocks.get(block_id)
    if question_block is None:
        raise _refuse(
            SwarmsBridgeRefusalCode.BRIEF_INVALID,
            f"Question block {block_id!r} does not exist in notebook project",
        )
    question_text = _BEARER_RE.sub("Bearer <redacted>", question_block.text).strip()
    if not question_text or len(question_text.encode("utf-8")) > MAX_QUESTION_BYTES:
        raise _refuse(
            SwarmsBridgeRefusalCode.BRIEF_INVALID,
            f"Question block text must be 1..{MAX_QUESTION_BYTES} UTF-8 bytes",
        )
    _reject_host_home_path("question_text", question_text)

    if isinstance(selected_attachment_paths, (str, bytes)):
        raise _refuse(
            SwarmsBridgeRefusalCode.UNAPPROVED_ATTACHMENT_REFUSED,
            "selected_attachment_paths must be a sequence of relative paths",
        )
    if len(selected_attachment_paths) > MAX_ATTACHMENTS:
        raise _refuse(
            SwarmsBridgeRefusalCode.UNAPPROVED_ATTACHMENT_REFUSED,
            f"Too many attachments ({len(selected_attachment_paths)} > {MAX_ATTACHMENTS})",
        )

    attachments: list[ApprovedAttachment] = []
    seen_paths: set[str] = set()
    for raw_path in selected_attachment_paths:
        att = _read_approved_attachment(project, raw_path)
        if att.relative_path not in seen_paths:
            seen_paths.add(att.relative_path)
            attachments.append(att)

    attachments.sort(key=lambda item: item.relative_path)
    criteria = StopCriteria(
        max_budget_usd=budget_str,
        max_wall_seconds=max_wall_seconds,
        max_branches=max_branches,
        stop_on_conclusive_evidence=bool(stop_on_conclusive_evidence),
    )
    question_digest = _sha256(question_text.encode("utf-8"))
    canonical_core = json.dumps(
        {
            "schema": INVESTIGATION_BRIEF_SCHEMA,
            "authority_class": AUTHORITY_CLASS_CUSTOMER_COMMISSION,
            "output_audience": out_audience.value,
            "reuse_prohibited": True,
            "project_id": snapshot.project_id,
            "project_revision": snapshot.revision,
            "question_block_id": block_id,
            "question_digest_sha256": question_digest,
            "budget_cap_usd": budget_str,
            "stop_criteria": criteria.to_dict(),
            "attachments": [att.to_dict() for att in attachments],
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    brief_digest = _sha256(canonical_core)

    return InvestigationBrief(
        schema=INVESTIGATION_BRIEF_SCHEMA,
        brief_id=f"brf-{brief_digest[:24]}",
        brief_digest_sha256=brief_digest,
        authority_class=AUTHORITY_CLASS_CUSTOMER_COMMISSION,
        output_audience=out_audience,
        reuse_prohibited=True,
        project_id=snapshot.project_id,
        project_revision=snapshot.revision,
        question_block_id=block_id,
        question_text=question_text,
        question_digest_sha256=question_digest,
        budget_cap_usd=budget_str,
        currency="USD",
        stop_criteria=criteria,
        attachments=tuple(attachments),
        created_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    )


def dispatch_investigation_brief(
    brief: InvestigationBrief,
    *,
    endpoint_url: str | None = None,
    auth_token: str | None = None,
    transport: Callable[[str, str, Mapping[str, str], Mapping[str, Any]], Mapping[str, Any]] | None = None,
    idempotency_key: str | None = None,
    allowed_hosts: Sequence[str] | None = None,
    offline: bool = False,
) -> Mapping[str, Any]:
    """Dispatch a prepared brief to Core ``POST /v1/investigations/briefs`` (fail-closed offline)."""
    if (
        offline
        or is_env_offline()
        or not endpoint_url
        or not str(endpoint_url).strip()
        or not auth_token
        or not str(auth_token).strip()
    ):
        raise _refuse(
            SwarmsBridgeRefusalCode.OFFLINE_REFUSED,
            "Investigation launch requires online mode, https endpoint_url, and auth_token",
        )
    try:
        cleaned_url = validate_https_origin(endpoint_url, allowed_hosts=allowed_hosts)
    except (ValueError, TypeError) as exc:
        raise _refuse(SwarmsBridgeRefusalCode.OFFLINE_REFUSED, str(exc)) from exc
    token_str = str(auth_token).strip()
    idem = (idempotency_key or f"scinv-{brief.brief_digest_sha256[:32]}").strip()
    if any(ch in token_str or ch in idem for ch in ("\r", "\n", "\x00")):
        raise _refuse(SwarmsBridgeRefusalCode.OFFLINE_REFUSED, "header control characters refused")
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token_str}",
        "Idempotency-Key": idem,
    }
    if transport is not None:
        return transport("POST", f"{cleaned_url}/v1/investigations/briefs", headers, brief.to_dict())
    raise _refuse(
        SwarmsBridgeRefusalCode.OFFLINE_REFUSED,
        "No online Swarms transport configured; inspect brief offline or provide a transport",
    )


@contextmanager
def _evidence_dir(project: NotebookProject, *, write: bool) -> Iterator[int | None]:
    with _open_root(project.notebook_root) as root:
        if write:
            try:
                os.mkdir(_EVIDENCE_DIR, mode=0o700, dir_fd=root)
            except FileExistsError:
                if not stat.S_ISDIR(os.stat(_EVIDENCE_DIR, dir_fd=root, follow_symlinks=False).st_mode):
                    raise _refuse(SwarmsBridgeRefusalCode.STORAGE_ERROR, "notebook evidence directory is unsafe") from None
        try:
            directory = os.open(_EVIDENCE_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
        except FileNotFoundError:
            if write:
                raise _refuse(SwarmsBridgeRefusalCode.STORAGE_ERROR, "notebook evidence directory unavailable") from None
            yield None
            return
        except OSError as exc:
            raise _refuse(SwarmsBridgeRefusalCode.STORAGE_ERROR, "notebook evidence directory open failed") from exc
        try:
            meta = os.fstat(directory)
            if meta.st_uid != os.getuid() or meta.st_mode & 0o077:
                raise _refuse(SwarmsBridgeRefusalCode.STORAGE_ERROR, "notebook evidence directory must be private (0700)")
            if write:
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield directory
        except OSError as exc:
            raise _refuse(SwarmsBridgeRefusalCode.STORAGE_ERROR, "notebook evidence lock failed") from exc
        finally:
            let_go(directory)


def _load_receipts(directory: int, project_id: str) -> dict[str, dict[str, Any]]:
    try:
        raw = _read(directory, _RECEIPTS_LEDGER)
    except ProjectError as exc:
        if exc.code == ProjectErrorCode.MISSING:
            return {}
        raise _refuse(SwarmsBridgeRefusalCode.STORAGE_ERROR, "swarms investigation ledger unreadable") from exc
    try:
        parsed = json.loads(raw)
        rows = parsed.get("investigations")
        if (
            parsed.get("schema") != INVESTIGATION_RECEIPTS_SCHEMA
            or parsed.get("project_id") != project_id
            or not isinstance(rows, dict)
            or len(rows) > MAX_RECEIPTS
        ):
            raise _refuse(SwarmsBridgeRefusalCode.STORAGE_ERROR, "swarms investigation ledger invalid")
        return rows
    except (ValueError, KeyError, TypeError) as exc:
        raise _refuse(SwarmsBridgeRefusalCode.STORAGE_ERROR, "swarms investigation ledger corrupt") from exc


def _coerce_branch_entries(
    branch_summary: Sequence[BranchSummaryEntry | Mapping[str, Any]],
) -> tuple[BranchSummaryEntry, ...]:
    entries: list[BranchSummaryEntry] = []
    seen: set[str] = set()
    for raw in branch_summary:
        if isinstance(raw, BranchSummaryEntry):
            entry = raw
        elif isinstance(raw, Mapping):
            entry = BranchSummaryEntry(
                branch_id=str(raw.get("branch_id") or "").strip(),
                approach=str(raw.get("approach") or "").strip(),
                status=str(raw.get("status") or "").strip().lower(),
                run_id=None if raw.get("run_id") is None else str(raw["run_id"]).strip() or None,
                outcome=None if raw.get("outcome") is None else str(raw["outcome"]).strip() or None,
            )
        else:
            raise _refuse(
                SwarmsBridgeRefusalCode.RECEIPT_INVALID,
                "branch_summary entries must be BranchSummaryEntry or mapping",
            )
        if not _SAFE_ID_RE.fullmatch(entry.branch_id) or not entry.approach or not entry.status:
            raise _refuse(
                SwarmsBridgeRefusalCode.RECEIPT_INVALID,
                "branch_summary entry requires safe branch_id, approach, and status",
            )
        _reject_host_home_path("branch.approach", entry.approach)
        if entry.outcome:
            _reject_host_home_path("branch.outcome", entry.outcome)
        if entry.branch_id in seen:
            raise _refuse(
                SwarmsBridgeRefusalCode.RECEIPT_INVALID,
                f"duplicate branch_id {entry.branch_id!r} in branch_summary",
            )
        seen.add(entry.branch_id)
        entries.append(entry)
    return tuple(entries)


def _receipt_from_dict(item: Mapping[str, Any]) -> InvestigationReceipt:
    return InvestigationReceipt(
        investigation_id=str(item["investigation_id"]),
        project_id=str(item["project_id"]),
        project_revision=str(item["project_revision"]),
        authority_class=str(item.get("authority_class") or AUTHORITY_CLASS_CUSTOMER_COMMISSION),
        output_audience=_coerce_audience(str(item.get("output_audience") or "private")),
        run_ids=tuple(str(r) for r in item["run_ids"]),
        branch_summary=_coerce_branch_entries(item.get("branch_summary") or ()),
        status=str(item["status"]),
        brief_id=item.get("brief_id"),
        brief_digest_sha256=item.get("brief_digest_sha256"),
        question_block_id=item.get("question_block_id"),
        budget_cap_usd=item.get("budget_cap_usd"),
        attached_at=str(item["attached_at"]),
        updated_at=str(item["updated_at"]),
        revision_count=int(item["revision_count"]),
    )


def attach_investigation_receipt(
    project: NotebookProject,
    investigation_id: str,
    run_ids: Sequence[str],
    branch_summary: Sequence[BranchSummaryEntry | Mapping[str, Any]],
    *,
    brief: InvestigationBrief | None = None,
    status: str = "running",
    audience: str | InvestigationAudience = "private",
) -> InvestigationReceipt:
    """Persist or update a durable Swarms investigation link without mutating notebook prose."""
    inv_id = str(investigation_id or "").strip()
    if not _SAFE_ID_RE.fullmatch(inv_id):
        raise _refuse(SwarmsBridgeRefusalCode.RECEIPT_INVALID, "investigation_id must be a safe non-empty identifier")
    cleaned_status = str(status or "").strip().lower()
    if cleaned_status not in _VALID_INVESTIGATION_STATUSES:
        raise _refuse(SwarmsBridgeRefusalCode.RECEIPT_INVALID, f"unsupported investigation status: {status!r}")
    if isinstance(run_ids, (str, bytes)):
        raise _refuse(SwarmsBridgeRefusalCode.RECEIPT_INVALID, "run_ids must be a sequence of run identifiers")
    norm_runs: list[str] = []
    for raw_run in run_ids:
        rid = str(raw_run or "").strip()
        if not _SAFE_ID_RE.fullmatch(rid):
            raise _refuse(SwarmsBridgeRefusalCode.RECEIPT_INVALID, f"invalid run_id: {raw_run!r}")
        if rid not in norm_runs:
            norm_runs.append(rid)
    if not norm_runs:
        raise _refuse(SwarmsBridgeRefusalCode.RECEIPT_INVALID, "attach_investigation_receipt requires at least one run_id")

    branches = _coerce_branch_entries(branch_summary)
    snapshot = project.read()
    out_audience = brief.output_audience if brief is not None else _coerce_audience(audience)
    if brief is not None and brief.project_id != snapshot.project_id:
        raise _refuse(
            SwarmsBridgeRefusalCode.RECEIPT_INVALID,
            "Investigation brief belongs to a different notebook project",
        )

    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    with _evidence_dir(project, write=True) as directory:
        assert directory is not None
        rows = _load_receipts(directory, snapshot.project_id)
        existing = rows.get(inv_id)
        if existing is None and len(rows) >= MAX_RECEIPTS:
            raise _refuse(SwarmsBridgeRefusalCode.STORAGE_ERROR, "investigation receipt limit reached")
        attached_at = str(existing["attached_at"]) if existing is not None else now
        rev_count = int(existing["revision_count"]) + 1 if existing is not None else 1
        pick = lambda key, val: val if brief is not None else (existing.get(key) if existing else None)
        receipt = InvestigationReceipt(
            investigation_id=inv_id,
            project_id=snapshot.project_id,
            project_revision=snapshot.revision,
            authority_class=AUTHORITY_CLASS_CUSTOMER_COMMISSION,
            output_audience=out_audience,
            run_ids=tuple(norm_runs),
            branch_summary=branches,
            status=cleaned_status,
            brief_id=pick("brief_id", brief.brief_id if brief else None),
            brief_digest_sha256=pick("brief_digest_sha256", brief.brief_digest_sha256 if brief else None),
            question_block_id=pick("question_block_id", brief.question_block_id if brief else None),
            budget_cap_usd=pick("budget_cap_usd", brief.budget_cap_usd if brief else None),
            attached_at=attached_at,
            updated_at=now,
            revision_count=rev_count,
        )
        rows[inv_id] = receipt.to_dict()
        raw = json.dumps(
            {
                "schema": INVESTIGATION_RECEIPTS_SCHEMA,
                "project_id": snapshot.project_id,
                "investigations": rows,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        _write(directory, _RECEIPTS_LEDGER, raw)

    return receipt


def load_investigation_receipt(project: NotebookProject, investigation_id: str) -> InvestigationReceipt:
    """Passively load one durable Swarms investigation receipt by investigation_id."""
    inv_id = str(investigation_id or "").strip()
    if not _SAFE_ID_RE.fullmatch(inv_id):
        raise _refuse(SwarmsBridgeRefusalCode.RECEIPT_INVALID, "investigation_id must be a safe non-empty identifier")
    snapshot = project.read()
    with _evidence_dir(project, write=False) as directory:
        if directory is None:
            raise _refuse(SwarmsBridgeRefusalCode.NOT_FOUND, f"Investigation {inv_id!r} is not attached to this notebook")
        rows = _load_receipts(directory, snapshot.project_id)
    found = rows.get(inv_id)
    if found is None:
        raise _refuse(SwarmsBridgeRefusalCode.NOT_FOUND, f"Investigation {inv_id!r} is not attached to this notebook")
    return _receipt_from_dict(found)


def list_investigation_receipts(project: NotebookProject) -> tuple[InvestigationReceipt, ...]:
    """Passively list all durable Swarms investigation receipts attached to this notebook."""
    snapshot = project.read()
    with _evidence_dir(project, write=False) as directory:
        if directory is None:
            return ()
        rows = _load_receipts(directory, snapshot.project_id)
    return tuple(_receipt_from_dict(rows[key]) for key in sorted(rows))


def reattach_status_payload(
    project: NotebookProject,
    investigation_id: str,
    *,
    live_status: Mapping[str, Any] | None = None,
    offline: bool = False,
) -> dict[str, Any]:
    """Build a deterministic reattach status payload after closing and reopening the notebook.

    When ``live_status`` is provided (and ``offline=False``), reconciles status/run_ids/branches
    durably in ``.synth-evidence/`` without modifying notebook prose. When ``offline=True`` or
    ``live_status is None``, serves the retained local receipt with zero network activity.
    """
    receipt = load_investigation_receipt(project, investigation_id)
    mode = "offline_cached"
    if live_status is not None and not offline:
        updated_status = str(live_status.get("status") or receipt.status).strip().lower()
        updated_runs = live_status.get("run_ids")
        if updated_runs is None:
            updated_runs = receipt.run_ids
        updated_branches = live_status.get("branch_summary")
        if updated_branches is None:
            updated_branches = receipt.branch_summary
        receipt = attach_investigation_receipt(
            project,
            receipt.investigation_id,
            updated_runs,
            updated_branches,
            status=updated_status,
            audience=receipt.output_audience,
        )
        mode = "live_synced"

    current_revision = project.read().revision
    return {
        "schema": "synth.notebook-investigation-reattach.v1",
        "investigation_id": receipt.investigation_id,
        "project_id": receipt.project_id,
        "attached_project_revision": receipt.project_revision,
        "current_project_revision": current_revision,
        "project_revision_matches": receipt.project_revision == current_revision,
        "authority_class": receipt.authority_class,
        "output_audience": receipt.output_audience.value,
        "status": receipt.status,
        "can_resume": receipt.status in _RESUMABLE_STATUSES,
        "reattach_mode": mode,
        "brief_id": receipt.brief_id,
        "brief_digest_sha256": receipt.brief_digest_sha256,
        "question_block_id": receipt.question_block_id,
        "budget_cap_usd": receipt.budget_cap_usd,
        "run_ids": list(receipt.run_ids),
        "branch_summary": [entry.to_dict() for entry in receipt.branch_summary],
        "attached_at": receipt.attached_at,
        "updated_at": receipt.updated_at,
        "revision_count": receipt.revision_count,
    }
