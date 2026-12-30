"""First-class permissioned cross-thread links, scoped reads, peer inbox messages, and `/thread` CLI."""

from __future__ import annotations

import errno
import hashlib
import json
import re
import shlex
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final
from uuid import uuid4

from . import owner_file
from .approval_marks import visible
from .plain_file import canonical, decode, read

__all__ = (
    "ERROR_CODES",
    "GRANTS_FILENAME",
    "GRANTS_SCHEMA",
    "INBOX_DIRNAME",
    "INBOX_SCHEMA",
    "MAX_BODY_CHARS",
    "MAX_BODY_LINES",
    "MAX_GRANTS",
    "MAX_INBOX_MESSAGES",
    "MAX_JOURNAL_ENTRY_CHARS",
    "MAX_JOURNAL_READ_TURNS",
    "MAX_NOTE_CHARS",
    "PEER_LINE_PREFIX",
    "RUNTIME_SOCKET_NAME",
    "STORE_DIRNAME",
    "ThreadGrant",
    "ThreadLinkError",
    "ThreadLinkStore",
    "ThreadPeerMessage",
    "ThreadScope",
    "ThreadSummary",
    "deliver_to_runtime",
    "format_peer_delivery",
    "frame_peer_body",
    "grant_id_for",
    "handle_thread_command",
    "normalize_scopes",
    "normalize_workspace",
    "read_target_journal",
    "safe_run_id",
    "sanitize_peer_body",
)

GRANTS_SCHEMA: Final = "synth.thread-links.v1"
INBOX_SCHEMA: Final = "synth.thread-inbox.v1"
STORE_DIRNAME: Final = "thread-links"
GRANTS_FILENAME: Final = "grants.json"
INBOX_DIRNAME: Final = "inbox"

MAX_GRANTS: Final = 128
MAX_INBOX_MESSAGES: Final = 64
MAX_BODY_CHARS: Final = 2000
MAX_BODY_LINES: Final = 32
MAX_NOTE_CHARS: Final = 240
MAX_RUN_ID_CHARS: Final = 128
MAX_READ_MESSAGES: Final = 16
MAX_READ_SUMMARY_CHARS: Final = 1200
MAX_JOURNAL_ENTRY_CHARS: Final = 500
MAX_JOURNAL_READ_TURNS: Final = 64
_DEFAULT_JOURNAL_READ_LIMIT: Final = 12
_MAX_DELIVERY_REASON_CHARS: Final = 160
_STORE_BYTES_BUDGET: Final = 240_000

PEER_LINE_PREFIX: Final = "│ "
RUNTIME_SOCKET_NAME: Final = "agent.sock"

_JOURNAL_MESSAGE_KINDS: Final[tuple[str, ...]] = (
    "input.received",
    "message.completed",
    "agent.message",
)
_JOURNAL_TURN_KINDS: Final[tuple[str, ...]] = (
    *_JOURNAL_MESSAGE_KINDS,
    "turn.finished",
)
_JOURNAL_MESSAGES_SQL: Final = (
    "SELECT seq, kind, payload FROM events "
    "WHERE run = ? AND kind IN ('input.received', 'message.completed', 'agent.message') "
    "ORDER BY seq DESC LIMIT ?"
)
_JOURNAL_FINISHED_SQL: Final = (
    "SELECT seq, kind, payload FROM events "
    "WHERE run = ? AND kind = 'turn.finished' "
    "AND (payload LIKE '%\"fault\"%' OR payload LIKE '%\"summary\"%' "
    "OR replace(payload, ' ', '') NOT LIKE '%\"message_ids\":[]%') "
    "ORDER BY seq DESC LIMIT ?"
)
_JOURNAL_FINISHED_FALLBACK_SQL: Final = (
    "SELECT seq, kind, payload FROM events "
    "WHERE run = ? AND kind = 'turn.finished' "
    "ORDER BY seq DESC LIMIT ?"
)

_PEM_SECRET_RE: Final = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"
)
_TOKEN_SECRET_RE: Final = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16})\b"
)
_AUTH_HEADER_SECRET_RE: Final = re.compile(
    r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{12,}"
)
_KV_SECRET_RE: Final = re.compile(
    r"(?i)\b(api[_-]?key|client[_-]?secret|secret|password|passwd|access[_-]?token|refresh[_-]?token|auth[_-]?token|private[_-]?key)\s*([=:])\s*([^\s,;\"']{8,})"
)

ERROR_CODES: Final[frozenset[str]] = frozenset({
    "thread_grant_required",
    "thread_grant_revoked",
    "thread_scope_denied",
    "thread_self_link",
    "thread_workspace_mismatch",
    "thread_not_found",
    "thread_owner_required",
    "thread_invalid_input",
})

_RUN_ID_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_GRANT_ID_RE: Final = re.compile(r"^tg_[0-9a-f]{10}$")
_MESSAGE_ID_RE: Final = re.compile(r"^tm_[0-9a-f]{12}$")

# Neutralize Unicode box-drawing chrome so peer text cannot forge owner approval cards.
_CARD_FRAME_TABLE: Final = str.maketrans({
    "╭": "+",
    "╮": "+",
    "╰": "+",
    "╯": "+",
    "┌": "+",
    "┐": "+",
    "└": "+",
    "┘": "+",
    "┏": "+",
    "┓": "+",
    "┗": "+",
    "┛": "+",
    "╔": "+",
    "╗": "+",
    "╚": "+",
    "╝": "+",
    "─": "-",
    "━": "-",
    "═": "=",
    "│": "|",
    "┃": "|",
    "║": "|",
})


class ThreadLinkError(ValueError):
    """Typed fail-closed refusal for cross-thread link permissions, state, or input."""

    def __init__(self, code: str, message: str = "") -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"unknown_thread_link_error_code: {code!r}")
        self.code = code
        self.detail = message
        super().__init__(f"{code}: {message}" if message else code)


class ThreadScope(StrEnum):
    """Closed permission scope lattice for cross-thread interaction."""

    READ = "read"
    MESSAGE = "message"
    STEER = "steer"

    def implies(self, required: ThreadScope) -> bool:
        """True when this scope grants REQUIRED under `steer > message > read`."""
        return _SCOPE_RANK[self] >= _SCOPE_RANK[required]

    @classmethod
    def parse(cls, value: ThreadScope | str) -> ThreadScope:
        if isinstance(value, cls):
            return value
        if not isinstance(value, str):
            raise ThreadLinkError("thread_invalid_input", f"invalid scope type: {type(value).__name__}")
        cleaned = value.strip().lower()
        try:
            return cls(cleaned)
        except ValueError as err:
            raise ThreadLinkError("thread_invalid_input", f"unknown scope: {visible(cleaned[:32])}") from err


_SCOPE_RANK: Final[Mapping[ThreadScope, int]] = MappingProxyType({
    ThreadScope.READ: 1,
    ThreadScope.MESSAGE: 2,
    ThreadScope.STEER: 3,
})


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _validate_run_id(run_id: object, label: str = "run_id") -> str:
    if not isinstance(run_id, str):
        raise ThreadLinkError("thread_invalid_input", f"{label} must be a string")
    cleaned = run_id.strip()
    if not cleaned or len(cleaned) > MAX_RUN_ID_CHARS or ".." in cleaned or not _RUN_ID_RE.fullmatch(cleaned):
        raise ThreadLinkError("thread_invalid_input", f"invalid {label}: {visible(cleaned[:64])}")
    return cleaned


def _validate_iso_timestamp(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ThreadLinkError("thread_invalid_input", f"{label} must be a non-empty timestamp")
    cleaned = value.strip()
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError as err:
        raise ThreadLinkError("thread_invalid_input", f"invalid {label}") from err
    if parsed.tzinfo is None:
        raise ThreadLinkError("thread_invalid_input", f"{label} requires timezone")
    return cleaned


def normalize_workspace(workspace: Path | str) -> str:
    """Canonicalize a workspace path; empty or NUL-bearing values fail closed."""
    if not isinstance(workspace, (Path, str)):
        raise ThreadLinkError("thread_invalid_input", "workspace must be a path")
    raw = str(workspace).strip()
    if not raw or "\0" in raw:
        raise ThreadLinkError("thread_invalid_input", "workspace required")
    return str(Path(raw).expanduser().resolve(strict=False))


def normalize_scopes(scopes: ThreadScope | str | Sequence[ThreadScope | str]) -> tuple[ThreadScope, ...]:
    """Validate, deduplicate, and order one or more scopes by hierarchy."""
    items: Sequence[ThreadScope | str]
    if isinstance(scopes, (ThreadScope, str)):
        items = (scopes,)
    elif isinstance(scopes, Sequence) and not isinstance(scopes, (bytes, bytearray)):
        items = scopes
    else:
        raise ThreadLinkError("thread_invalid_input", "scopes must be a scope or sequence of scopes")
    if not items:
        raise ThreadLinkError("thread_invalid_input", "at least one scope required")
    parsed = {ThreadScope.parse(item) for item in items}
    return tuple(sorted(parsed, key=lambda scope: _SCOPE_RANK[scope]))


def grant_id_for(source_run: str, target_run: str, workspace: Path | str) -> str:
    """Deterministic `tg_<10hex>` grant identifier bound to `(source_run, target_run, workspace)`."""
    src = _validate_run_id(source_run, "source_run")
    dst = _validate_run_id(target_run, "target_run")
    if src == dst:
        raise ThreadLinkError("thread_self_link", f"cannot link thread {src} to itself")
    ws = normalize_workspace(workspace)
    digest = hashlib.sha256(f"{src}\0{dst}\0{ws}".encode()).hexdigest()[:10]
    return f"tg_{digest}"


def safe_run_id(run_id: str) -> str:
    """Filesystem-safe, case-collision-resistant inbox stem for RUN_ID."""
    validated = _validate_run_id(run_id, "run_id")
    digest = hashlib.sha256(validated.encode()).hexdigest()[:10]
    return f"{validated[:64]}-{digest}"


def _bound_line(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def sanitize_peer_body(
    text: str,
    *,
    max_chars: int = MAX_BODY_CHARS,
    max_lines: int = MAX_BODY_LINES,
) -> str:
    """Bound and visibly sanitize peer message text so it cannot spoof terminals or owner cards."""
    if not isinstance(text, str):
        raise ThreadLinkError("thread_invalid_input", "message body must be a string")
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.strip():
        raise ThreadLinkError("thread_invalid_input", "message body required")

    raw_lines = normalized.split("\n")
    clipped_lines = raw_lines[:max_lines]
    sanitized_lines = [visible(line).translate(_CARD_FRAME_TABLE) for line in clipped_lines]
    if len(raw_lines) > max_lines:
        sanitized_lines[-1] = _bound_line(sanitized_lines[-1], max(1, max_chars - 1)) + "…"

    joined = "\n".join(sanitized_lines)
    if len(joined) > max_chars:
        joined = joined[: max(0, max_chars - 1)] + "…"
    return joined


def frame_peer_body(body: str) -> str:
    """Prefix every line of peer text with `│ ` to visually separate peer content from owner cards."""
    sanitized = sanitize_peer_body(body)
    return "\n".join(f"{PEER_LINE_PREFIX}{line}" for line in sanitized.split("\n"))


def _quote_lines(text: str) -> str:
    return "\n".join(f"{PEER_LINE_PREFIX}{line}" for line in text.split("\n"))


def format_peer_delivery(
    source_run: str,
    grant_id: str,
    scope: ThreadScope | str,
    body: str,
) -> str:
    """Format peer text with provenance header and `│ `-quoted lines for target runtime delivery."""
    src = _validate_run_id(source_run, "source_run")
    if not isinstance(grant_id, str) or not _GRANT_ID_RE.fullmatch(grant_id):
        raise ThreadLinkError("thread_invalid_input", f"invalid grant_id: {grant_id!r}")
    parsed_scope = ThreadScope.parse(scope)
    framed = frame_peer_body(body)
    return f"[Peer thread {src} · grant {grant_id} · {parsed_scope.value}]\n{framed}"


def _sanitize_delivery_reason(raw: object, *, fallback: str = "rejected") -> str:
    text = str(raw or "").replace("\r\n", " ").replace("\r", " ").replace("\n", " ").strip()
    if not text:
        return fallback
    cleaned = _bound_line(visible(text).translate(_CARD_FRAME_TABLE), _MAX_DELIVERY_REASON_CHARS)
    return cleaned or fallback


def _validate_delivery_status(status: object, *, delivered: bool) -> str:
    if not isinstance(status, str) or not status.strip():
        raise ThreadLinkError("thread_invalid_input", "delivery_status must be a non-empty string")
    cleaned = status.strip()
    if cleaned == "delivered":
        if not delivered:
            raise ThreadLinkError("thread_invalid_input", "delivery_status 'delivered' requires delivered_to_runtime=True")
        return "delivered"
    if delivered:
        raise ThreadLinkError("thread_invalid_input", "delivered_to_runtime=True requires delivery_status='delivered'")
    if cleaned == "inbox_only":
        return "inbox_only"
    if cleaned.startswith("refused:"):
        reason_raw = cleaned[len("refused:") :].strip()
        if not reason_raw:
            raise ThreadLinkError("thread_invalid_input", "refused delivery_status requires a reason")
        return f"refused:{_sanitize_delivery_reason(reason_raw)}"
    raise ThreadLinkError("thread_invalid_input", f"invalid delivery_status: {visible(cleaned[:48])}")


def _redact_secrets(text: str) -> str:
    redacted = _PEM_SECRET_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    redacted = _AUTH_HEADER_SECRET_RE.sub(r"\1 [REDACTED]", redacted)
    redacted = _KV_SECRET_RE.sub(r"\1\2[REDACTED]", redacted)
    return _TOKEN_SECRET_RE.sub("[REDACTED]", redacted)


def _sanitize_note(note: object) -> str:
    if note is None or note == "":
        return ""
    if not isinstance(note, str):
        raise ThreadLinkError("thread_invalid_input", "note must be a string")
    single_line = " ".join(note.replace("\r\n", "\n").replace("\r", "\n").split("\n")).strip()
    return _bound_line(visible(single_line).translate(_CARD_FRAME_TABLE), MAX_NOTE_CHARS)


@dataclass(frozen=True, slots=True)
class ThreadGrant:
    """Owner-authorized permission grant from `source_run` to `target_run` within one workspace."""

    grant_id: str
    source_run: str
    target_run: str
    workspace: str
    scopes: tuple[ThreadScope, ...]
    granted_at: str
    revoked: bool = False
    revoked_at: str | None = None
    note: str = ""

    def __post_init__(self) -> None:
        src = _validate_run_id(self.source_run, "source_run")
        dst = _validate_run_id(self.target_run, "target_run")
        if src == dst:
            raise ThreadLinkError("thread_self_link", f"cannot link thread {src} to itself")
        ws = normalize_workspace(self.workspace)
        if not isinstance(self.grant_id, str) or not _GRANT_ID_RE.fullmatch(self.grant_id):
            raise ThreadLinkError("thread_invalid_input", f"invalid grant_id: {self.grant_id!r}")
        expected_id = grant_id_for(src, dst, ws)
        if self.grant_id != expected_id:
            raise ThreadLinkError("thread_invalid_input", f"grant_id mismatch: {self.grant_id!r}")
        scopes = normalize_scopes(self.scopes)
        granted_at = _validate_iso_timestamp(self.granted_at, "granted_at")
        if not isinstance(self.revoked, bool):
            raise ThreadLinkError("thread_invalid_input", "revoked must be a bool")
        revoked_at: str | None = None
        if self.revoked:
            revoked_at = _validate_iso_timestamp(self.revoked_at, "revoked_at")
        elif self.revoked_at is not None:
            raise ThreadLinkError("thread_invalid_input", "revoked_at requires revoked=True")
        cleaned_note = _sanitize_note(self.note)

        object.__setattr__(self, "source_run", src)
        object.__setattr__(self, "target_run", dst)
        object.__setattr__(self, "workspace", ws)
        object.__setattr__(self, "scopes", scopes)
        object.__setattr__(self, "granted_at", granted_at)
        object.__setattr__(self, "revoked_at", revoked_at)
        object.__setattr__(self, "note", cleaned_note)

    def allows(self, scope: ThreadScope | str) -> bool:
        """True iff this grant is active (not revoked) and implies SCOPE."""
        required = ThreadScope.parse(scope)
        if self.revoked:
            return False
        return any(granted.implies(required) for granted in self.scopes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "grant_id": self.grant_id,
            "source_run": self.source_run,
            "target_run": self.target_run,
            "workspace": self.workspace,
            "scopes": [scope.value for scope in self.scopes],
            "granted_at": self.granted_at,
            "revoked": self.revoked,
            "revoked_at": self.revoked_at,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ThreadGrant:
        if not isinstance(raw, Mapping):
            raise ThreadLinkError("thread_invalid_input", "grant entry must be a mapping")
        raw_scopes = raw.get("scopes")
        if not isinstance(raw_scopes, list):
            raise ThreadLinkError("thread_invalid_input", "grant scopes must be a list")
        return cls(
            grant_id=raw.get("grant_id", ""),
            source_run=raw.get("source_run", ""),
            target_run=raw.get("target_run", ""),
            workspace=raw.get("workspace", ""),
            scopes=normalize_scopes(raw_scopes),
            granted_at=raw.get("granted_at", ""),
            revoked=raw.get("revoked", False),
            revoked_at=raw.get("revoked_at"),
            note=raw.get("note", ""),
        )


def _operation_id(grant_id: str, message_id: str) -> str:
    return hashlib.sha256(f"{grant_id}\0{message_id}".encode()).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class ThreadPeerMessage:
    """Sanitized, provenance-tagged peer message stored in a target thread's inbox."""

    message_id: str
    source_run: str
    target_run: str
    scope: ThreadScope
    body: str
    sent_at: str
    grant_id: str
    acknowledged: bool = False
    delivered_to_runtime: bool = False
    delivered_seq: int | None = None
    delivery_status: str = "inbox_only"

    def __post_init__(self) -> None:
        if not isinstance(self.message_id, str) or not _MESSAGE_ID_RE.fullmatch(self.message_id):
            raise ThreadLinkError("thread_invalid_input", f"invalid message_id: {self.message_id!r}")
        src = _validate_run_id(self.source_run, "source_run")
        dst = _validate_run_id(self.target_run, "target_run")
        if src == dst:
            raise ThreadLinkError("thread_self_link", f"cannot message thread {src} from itself")
        scope = ThreadScope.parse(self.scope)
        if scope is ThreadScope.READ:
            raise ThreadLinkError("thread_scope_denied", "peer message requires message or steer scope")
        if not isinstance(self.grant_id, str) or not _GRANT_ID_RE.fullmatch(self.grant_id):
            raise ThreadLinkError("thread_invalid_input", f"invalid grant_id: {self.grant_id!r}")
        sanitized = sanitize_peer_body(self.body)
        sent_at = _validate_iso_timestamp(self.sent_at, "sent_at")
        if not isinstance(self.acknowledged, bool):
            raise ThreadLinkError("thread_invalid_input", "acknowledged must be a bool")
        if not isinstance(self.delivered_to_runtime, bool):
            raise ThreadLinkError("thread_invalid_input", "delivered_to_runtime must be a bool")
        if self.delivered_seq is not None and (type(self.delivered_seq) is not int or self.delivered_seq < 0):
            raise ThreadLinkError("thread_invalid_input", "delivered_seq must be a non-negative int or None")
        status = _validate_delivery_status(self.delivery_status, delivered=self.delivered_to_runtime)

        object.__setattr__(self, "source_run", src)
        object.__setattr__(self, "target_run", dst)
        object.__setattr__(self, "scope", scope)
        object.__setattr__(self, "body", sanitized)
        object.__setattr__(self, "sent_at", sent_at)
        object.__setattr__(self, "delivery_status", status)

    @property
    def operation_id(self) -> str:
        """The queue identity of this delivery, distinct from any copy the owner later pastes."""
        return _operation_id(self.grant_id, self.message_id)

    @property
    def framed_body(self) -> str:
        """Message body with `│ ` prefix on every line."""
        return frame_peer_body(self.body)

    def to_dict(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "source_run": self.source_run,
            "target_run": self.target_run,
            "scope": self.scope.value,
            "body": self.body,
            "sent_at": self.sent_at,
            "grant_id": self.grant_id,
            "acknowledged": self.acknowledged,
            "delivered_to_runtime": self.delivered_to_runtime,
            "delivered_seq": self.delivered_seq,
            "delivery_status": self.delivery_status,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ThreadPeerMessage:
        if not isinstance(raw, Mapping):
            raise ThreadLinkError("thread_invalid_input", "message entry must be a mapping")
        delivered_to_runtime = raw.get("delivered_to_runtime", False)
        delivered_seq = raw.get("delivered_seq")
        raw_status = raw.get("delivery_status")
        if raw_status is None:
            delivery_status = "delivered" if delivered_to_runtime is True else "inbox_only"
        else:
            delivery_status = raw_status
        return cls(
            message_id=raw.get("message_id", ""),
            source_run=raw.get("source_run", ""),
            target_run=raw.get("target_run", ""),
            scope=ThreadScope.parse(raw.get("scope", "")),
            body=raw.get("body", ""),
            sent_at=raw.get("sent_at", ""),
            grant_id=raw.get("grant_id", ""),
            acknowledged=raw.get("acknowledged", False),
            delivered_to_runtime=delivered_to_runtime,
            delivered_seq=delivered_seq,
            delivery_status=delivery_status,
        )


@dataclass(frozen=True, slots=True)
class ThreadSummary:
    """Compact link and inbox summary for a thread relative to the current run."""

    run: str
    title: str
    workspace: str
    active: bool
    inbound_links: int
    outbound_links: int
    unread_messages: int
    scopes_from_here: tuple[str, ...]
    scopes_to_here: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run": self.run,
            "title": self.title,
            "workspace": self.workspace,
            "active": self.active,
            "inbound_links": self.inbound_links,
            "outbound_links": self.outbound_links,
            "unread_messages": self.unread_messages,
            "scopes_from_here": list(self.scopes_from_here),
            "scopes_to_here": list(self.scopes_to_here),
        }


def _reject_symlink_chain(path: Path, stop_at: Path) -> None:
    """Fail closed if PATH or any directory under STOP_AT is a symlink."""
    candidates: list[Path] = []
    current = path
    while True:
        candidates.append(current)
        if current == stop_at or current.parent == current:
            break
        current = current.parent
    for candidate in reversed(candidates):
        if candidate.is_symlink():
            raise ThreadLinkError("thread_invalid_input", f"symlink_refused: {visible(candidate.name)}")


def _read_plain_checked(path: Path, root: Path) -> bytes | None:
    _reject_symlink_chain(path, root)
    try:
        return read(path)
    except OSError as err:
        if err.errno == errno.ELOOP:
            raise ThreadLinkError("thread_invalid_input", f"symlink_refused: {visible(path.name)}") from err
        raise ThreadLinkError("thread_invalid_input", f"unreadable_store_file: {visible(path.name)}") from err
    except ValueError as err:
        raise ThreadLinkError("thread_invalid_input", f"invalid_store_file: {visible(path.name)}") from err


def _sanitize_read_value(value: Any, *, max_chars: int = MAX_READ_SUMMARY_CHARS) -> str:
    if value is None:
        return ""
    raw = str(value).replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return ""
    lines = [visible(line).translate(_CARD_FRAME_TABLE) for line in raw.split("\n")[:MAX_BODY_LINES]]
    return _bound_line("\n".join(lines), max_chars)


def _delivery_refusal_reason(err: Exception, *, fallback: str = "rejected") -> str:
    text = str(err).strip()
    if text:
        return _sanitize_delivery_reason(text, fallback=fallback)
    refusal = getattr(err, "refusal", None)
    if isinstance(refusal, Mapping) and isinstance(refusal.get("code"), str) and refusal["code"].strip():
        return _sanitize_delivery_reason(refusal["code"], fallback=fallback)
    return fallback


def deliver_to_runtime(
    state_dir: Path,
    target_run: str,
    operation_id: str,
    framed_text: str,
    *,
    steer: bool = False,
) -> dict[str, Any]:
    """Deliver framed peer input to TARGET_RUN's live runtime `core` queue without spawning a daemon."""
    dst = _validate_run_id(target_run, "target_run")
    if (
        not isinstance(operation_id, str)
        or not operation_id.strip()
        or len(operation_id) > 64
        or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in operation_id)
    ):
        raise ThreadLinkError("thread_invalid_input", "invalid operation_id")
    if not isinstance(framed_text, str) or not framed_text.strip():
        raise ThreadLinkError("thread_invalid_input", "framed_text must be a non-empty string")
    if not isinstance(steer, bool):
        raise ThreadLinkError("thread_invalid_input", "steer must be a bool")

    state_path = Path(state_dir).expanduser()
    sock_path = state_path / RUNTIME_SOCKET_NAME
    if sock_path.is_symlink():
        return {"delivered": False, "status": "refused:symlink_socket"}
    if not sock_path.exists():
        return {"delivered": False, "status": "inbox_only"}

    from .client import Client, Rejected

    client = Client(state_path, dst)
    try:
        receipt = client.send(
            "submit_input",
            id=operation_id,
            target="core",
            parts=[{"type": "text", "text": framed_text}],
        )
    except (FileNotFoundError, ConnectionRefusedError):
        return {"delivered": False, "status": "inbox_only"}
    except Rejected as err:
        return {"delivered": False, "status": f"refused:{_delivery_refusal_reason(err)}"}
    except TimeoutError as err:
        return {"delivered": False, "status": f"refused:{_delivery_refusal_reason(err, fallback='timeout')}"}
    except (OSError, ValueError) as err:
        return {"delivered": False, "status": f"refused:{_delivery_refusal_reason(err)}"}
    finally:
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            close_fn()

    if not isinstance(receipt, Mapping):
        return {"delivered": False, "status": "refused:invalid_receipt"}
    raw_seq = receipt.get("seq")
    seq = raw_seq if type(raw_seq) is int and raw_seq >= 0 else None
    return {"delivered": True, "seq": seq, "status": "delivered"}


def _extract_journal_entry(seq: int, kind: str, raw_payload: Any) -> dict[str, Any] | None:
    try:
        payload = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
    except ValueError:
        return None
    if not isinstance(payload, Mapping):
        return None

    role = ""
    raw_text = ""
    if kind == "input.received":
        sender = payload.get("from")
        if isinstance(sender, str) and sender.strip() and sender.strip().lower() != "owner":
            role = sender.strip()
        else:
            role = "user"
        raw_parts = payload.get("parts")
        if isinstance(raw_parts, list):
            chunks: list[str] = []
            for part in raw_parts:
                if not isinstance(part, Mapping):
                    continue
                ptype = part.get("type")
                if ptype == "text" and isinstance(part.get("text"), str) and part["text"].strip():
                    chunks.append(part["text"])
                elif ptype == "blob":
                    byte_count = part.get("bytes")
                    if type(byte_count) is int and byte_count >= 0:
                        chunks.append(f"[attachment · {byte_count} bytes]")
                    else:
                        chunks.append("[attachment]")
            raw_text = "\n".join(chunks)
        elif isinstance(payload.get("text"), str):
            raw_text = payload["text"]
    elif kind == "message.completed":
        raw_role = payload.get("role")
        role = raw_role.strip() if isinstance(raw_role, str) and raw_role.strip() else "core"
        text_val = payload.get("text")
        if isinstance(text_val, str) and text_val.strip():
            raw_text = text_val
        elif isinstance(payload.get("text_ref"), Mapping):
            byte_count = payload["text_ref"].get("bytes")
            if type(byte_count) is int and byte_count >= 0:
                raw_text = f"[stored message · {byte_count} bytes]"
            else:
                raw_text = "[stored message]"
    elif kind == "agent.message":
        sender = payload.get("from")
        target = payload.get("to")
        if isinstance(sender, str) and sender.strip():
            role = f"{sender.strip()}->{target.strip()}" if isinstance(target, str) and target.strip() else sender.strip()
        else:
            role = "agent"
        summary_val = payload.get("summary")
        if isinstance(summary_val, str) and summary_val.strip():
            raw_text = summary_val
        elif isinstance(payload.get("text"), str) and payload["text"].strip():
            raw_text = payload["text"]
    elif kind == "turn.finished":
        raw_role = payload.get("role")
        role = raw_role.strip() if isinstance(raw_role, str) and raw_role.strip() else "core"
        summary_val = payload.get("summary")
        fault = payload.get("fault")
        if isinstance(summary_val, str) and summary_val.strip():
            raw_text = summary_val
        elif isinstance(fault, Mapping):
            cause = fault.get("cause") or fault.get("code")
            if isinstance(cause, str) and cause.strip():
                raw_text = f"Turn failed · {cause.strip()}"
            else:
                raw_text = "Turn failed"
        else:
            outcome = payload.get("outcome")
            if isinstance(outcome, str) and outcome.strip():
                raw_text = f"Turn finished · {outcome.strip()}"
            elif isinstance(outcome, Mapping):
                out_kind = outcome.get("kind")
                out_reason = outcome.get("reason")
                if isinstance(out_kind, str) and out_kind.strip():
                    if isinstance(out_reason, str) and out_reason.strip():
                        raw_text = f"Turn finished · {out_kind.strip()} ({out_reason.strip()})"
                    else:
                        raw_text = f"Turn finished · {out_kind.strip()}"
                else:
                    raw_text = "Turn finished"
            else:
                raw_text = "Turn finished"
    else:
        return None

    clean_text = _sanitize_read_value(_redact_secrets(raw_text), max_chars=MAX_JOURNAL_ENTRY_CHARS)
    if not clean_text:
        return None
    clean_role = _sanitize_read_value(role or "thread", max_chars=48) or "thread"
    return {
        "seq": seq,
        "kind": kind,
        "role": clean_role,
        "text": clean_text,
    }


def _is_substantive_turn_finished(raw_payload: Any) -> bool:
    try:
        payload = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
    except ValueError:
        return False
    if not isinstance(payload, Mapping):
        return False
    summary = payload.get("summary")
    if isinstance(summary, str) and summary.strip():
        return True
    if isinstance(payload.get("fault"), Mapping):
        return True
    # Silent manager/cadence ticks complete with empty `message_ids: []` and no summary or fault.
    outcome = payload.get("outcome")
    outcome_kind = (
        outcome.get("kind").strip().lower()
        if isinstance(outcome, Mapping) and isinstance(outcome.get("kind"), str)
        else outcome.strip().lower()
        if isinstance(outcome, str)
        else ""
    )
    return not (outcome_kind in ("", "completed") and payload.get("message_ids") == [])


def read_target_journal(
    state_dir: Path,
    target_run: str,
    *,
    limit: int = _DEFAULT_JOURNAL_READ_LIMIT,
) -> list[dict[str, Any]]:
    """Read recent sanitized turns for TARGET_RUN from `journal.sqlite` in strictly read-only mode."""
    dst = _validate_run_id(target_run, "target_run")
    if type(limit) is not int or limit < 1:
        raise ThreadLinkError("thread_invalid_input", "limit must be a positive integer")
    bounded_limit = min(limit, MAX_JOURNAL_READ_TURNS)

    state_path = Path(state_dir).expanduser()
    journal_path = state_path / "journal.sqlite"
    _reject_symlink_chain(journal_path, state_path)
    if not journal_path.is_file():
        return []

    uri = f"{journal_path.resolve().as_uri()}?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as conn:
            conn.execute("PRAGMA query_only=ON")
            msg_rows = conn.execute(_JOURNAL_MESSAGES_SQL, (dst, bounded_limit)).fetchall()
            fin_rows = conn.execute(_JOURNAL_FINISHED_SQL, (dst, bounded_limit)).fetchall()
            if not msg_rows and not fin_rows:
                fin_rows = conn.execute(_JOURNAL_FINISHED_FALLBACK_SQL, (dst, bounded_limit)).fetchall()
    except (sqlite3.Error, OSError) as err:
        raise ThreadLinkError("thread_invalid_input", f"journal_read_failed: {visible(str(err)[:160])}") from err

    if msg_rows:
        substantive_fin = [r for r in fin_rows if _is_substantive_turn_finished(r[2])]
        combined = sorted((*msg_rows, *substantive_fin), key=lambda row: row[0])[-bounded_limit:]
    else:
        combined = list(reversed(fin_rows[:bounded_limit]))

    entries: list[dict[str, Any]] = []
    for seq, kind, raw_payload in combined:
        if type(seq) is not int or kind not in _JOURNAL_TURN_KINDS:
            continue
        entry = _extract_journal_entry(seq, kind, raw_payload)
        if entry is not None:
            entries.append(entry)
    return entries


def _parse_delivery_receipt(raw: Mapping[str, Any] | None) -> tuple[bool, int | None, str]:
    if raw is None:
        return False, None, "inbox_only"
    if not isinstance(raw, Mapping):
        raise ThreadLinkError("thread_invalid_input", "deliver callback must return a mapping or None")
    delivered = raw.get("delivered", False)
    if not isinstance(delivered, bool):
        raise ThreadLinkError("thread_invalid_input", "delivery receipt 'delivered' must be a bool")
    raw_seq = raw.get("seq")
    if raw_seq is not None and (type(raw_seq) is not int or raw_seq < 0):
        raise ThreadLinkError("thread_invalid_input", "delivery receipt 'seq' must be a non-negative int or None")
    raw_status = raw.get("status")
    if raw_status is None:
        status = "delivered" if delivered else "inbox_only"
    else:
        status = _validate_delivery_status(raw_status, delivered=delivered)
    return delivered, raw_seq, status


class ThreadLinkStore:
    """Atomic, owner-only, bounded store for cross-thread grants and per-target peer inboxes."""

    def __init__(
        self,
        state_dir: Path,
        *,
        max_grants: int = MAX_GRANTS,
        max_inbox_messages: int = MAX_INBOX_MESSAGES,
    ) -> None:
        if type(max_grants) is not int or max_grants < 1:
            raise ThreadLinkError("thread_invalid_input", "max_grants must be a positive integer")
        if type(max_inbox_messages) is not int or max_inbox_messages < 1:
            raise ThreadLinkError("thread_invalid_input", "max_inbox_messages must be a positive integer")
        self._state_dir = Path(state_dir)
        self._dir = self._state_dir / STORE_DIRNAME
        self._grants_path = self._dir / GRANTS_FILENAME
        self._inbox_dir = self._dir / INBOX_DIRNAME
        self._max_grants = max_grants
        self._max_inbox_messages = max_inbox_messages

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    @property
    def grants_path(self) -> Path:
        return self._grants_path

    def inbox_path(self, target_run: str) -> Path:
        return self._inbox_dir / f"{safe_run_id(target_run)}.json"

    def _parse_grants(self, raw: bytes | None) -> list[ThreadGrant]:
        if raw is None:
            return []
        try:
            doc = decode(raw)
        except ValueError as err:
            raise ThreadLinkError("thread_invalid_input", "corrupt grants store") from err
        if doc.get("schema") != GRANTS_SCHEMA or not isinstance(doc.get("grants"), list):
            raise ThreadLinkError("thread_invalid_input", "invalid grants schema")
        return [ThreadGrant.from_dict(item) for item in doc["grants"]]

    def _encode_grants(self, grants: Sequence[ThreadGrant]) -> bytes:
        bounded = list(grants[: self._max_grants])
        encoded = canonical({"schema": GRANTS_SCHEMA, "grants": [item.to_dict() for item in bounded]})
        while len(encoded) > _STORE_BYTES_BUDGET and len(bounded) > 1:
            bounded.pop()
            encoded = canonical({"schema": GRANTS_SCHEMA, "grants": [item.to_dict() for item in bounded]})
        return encoded

    def _parse_inbox(self, raw: bytes | None) -> list[ThreadPeerMessage]:
        if raw is None:
            return []
        try:
            doc = decode(raw)
        except ValueError as err:
            raise ThreadLinkError("thread_invalid_input", "corrupt inbox store") from err
        if doc.get("schema") != INBOX_SCHEMA or not isinstance(doc.get("messages"), list):
            raise ThreadLinkError("thread_invalid_input", "invalid inbox schema")
        return [ThreadPeerMessage.from_dict(item) for item in doc["messages"]]

    def _encode_inbox(self, messages: Sequence[ThreadPeerMessage]) -> bytes:
        bounded = list(messages[: self._max_inbox_messages])
        encoded = canonical({"schema": INBOX_SCHEMA, "messages": [item.to_dict() for item in bounded]})
        while len(encoded) > _STORE_BYTES_BUDGET and len(bounded) > 1:
            bounded.pop()
            encoded = canonical({"schema": INBOX_SCHEMA, "messages": [item.to_dict() for item in bounded]})
        return encoded

    def _load_all_grants(self) -> list[ThreadGrant]:
        return self._parse_grants(_read_plain_checked(self._grants_path, self._state_dir))

    def grant(
        self,
        source_run: str,
        target_run: str,
        workspace: Path | str,
        scopes: ThreadScope | str | Sequence[ThreadScope | str],
        *,
        note: str = "",
        bidirectional: bool = False,
    ) -> list[ThreadGrant]:
        """Atomically grant scoped access from SOURCE_RUN to TARGET_RUN (and optionally back)."""
        if not isinstance(bidirectional, bool):
            raise ThreadLinkError("thread_invalid_input", "bidirectional must be a bool")
        src = _validate_run_id(source_run, "source_run")
        dst = _validate_run_id(target_run, "target_run")
        if src == dst:
            raise ThreadLinkError("thread_self_link", f"cannot link thread {src} to itself")
        ws = normalize_workspace(workspace)
        normalized_scopes = normalize_scopes(scopes)
        cleaned_note = _sanitize_note(note)
        now_iso = _now_iso()

        pairs = [(src, dst), (dst, src)] if bidirectional else [(src, dst)]
        created = [
            ThreadGrant(
                grant_id=grant_id_for(a, b, ws),
                source_run=a,
                target_run=b,
                workspace=ws,
                scopes=normalized_scopes,
                granted_at=now_iso,
                revoked=False,
                revoked_at=None,
                note=cleaned_note,
            )
            for a, b in pairs
        ]

        _reject_symlink_chain(self._grants_path, self._state_dir)
        try:
            with owner_file.exclusive(self._dir, GRANTS_FILENAME):
                before = _read_plain_checked(self._grants_path, self._state_dir)
                existing = self._parse_grants(before)
                by_id: dict[str, ThreadGrant] = {item.grant_id: item for item in existing}
                order: list[str] = [item.grant_id for item in existing]
                for item in created:
                    if item.grant_id in by_id:
                        order.remove(item.grant_id)
                    by_id[item.grant_id] = item
                    order.insert(0, item.grant_id)

                # Prefer active grants over revoked entries during bounded eviction.
                combined = [by_id[gid] for gid in order]
                combined.sort(
                    key=lambda g: (not g.revoked, g.granted_at, -order.index(g.grant_id)),
                    reverse=True,
                )
                retained = combined[: self._max_grants]
                owner_file.replace(self._grants_path, before, self._encode_grants(retained))
        except ThreadLinkError:
            raise
        except (OSError, ValueError) as err:
            raise ThreadLinkError("thread_invalid_input", f"grant_write_failed: {err}") from err
        return created

    def revoke(
        self,
        source_run: str,
        target_run: str,
        *,
        both_directions: bool = True,
        workspace: Path | str | None = None,
    ) -> int:
        """Atomically mark matching active grants as revoked; returns newly revoked count."""
        if not isinstance(both_directions, bool):
            raise ThreadLinkError("thread_invalid_input", "both_directions must be a bool")
        src = _validate_run_id(source_run, "source_run")
        dst = _validate_run_id(target_run, "target_run")
        if src == dst:
            raise ThreadLinkError("thread_self_link", f"cannot unlink thread {src} from itself")
        ws_filter = normalize_workspace(workspace) if workspace is not None else None
        target_pairs = {(src, dst), (dst, src)} if both_directions else {(src, dst)}
        now_iso = _now_iso()

        _reject_symlink_chain(self._grants_path, self._state_dir)
        try:
            with owner_file.exclusive(self._dir, GRANTS_FILENAME):
                before = _read_plain_checked(self._grants_path, self._state_dir)
                existing = self._parse_grants(before)
                updated: list[ThreadGrant] = []
                revoked_count = 0
                for item in existing:
                    matches_pair = (item.source_run, item.target_run) in target_pairs
                    matches_ws = ws_filter is None or item.workspace == ws_filter
                    if matches_pair and matches_ws and not item.revoked:
                        updated.append(replace(item, revoked=True, revoked_at=now_iso))
                        revoked_count += 1
                    else:
                        updated.append(item)
                if revoked_count > 0:
                    owner_file.replace(self._grants_path, before, self._encode_grants(updated))
                return revoked_count
        except ThreadLinkError:
            raise
        except (OSError, ValueError) as err:
            raise ThreadLinkError("thread_invalid_input", f"revoke_write_failed: {err}") from err

    def check_permission(
        self,
        source_run: str,
        target_run: str,
        workspace: Path | str,
        required: ThreadScope | str,
    ) -> ThreadGrant:
        """Fail-closed permission check for SOURCE_RUN -> TARGET_RUN in WORKSPACE."""
        src = _validate_run_id(source_run, "source_run")
        dst = _validate_run_id(target_run, "target_run")
        if src == dst:
            raise ThreadLinkError("thread_self_link", f"cannot access thread {src} from itself")
        ws = normalize_workspace(workspace)
        req = ThreadScope.parse(required)

        grants = self._load_all_grants()
        matching_pair = [g for g in grants if g.source_run == src and g.target_run == dst]
        if not matching_pair:
            raise ThreadLinkError("thread_grant_required", f"no grant from {src} to {dst}")

        same_ws = [g for g in matching_pair if g.workspace == ws]
        if not same_ws:
            raise ThreadLinkError("thread_workspace_mismatch", f"grant for {src} -> {dst} belongs to another workspace")

        active = [g for g in same_ws if not g.revoked]
        if not active:
            raise ThreadLinkError("thread_grant_revoked", f"grant from {src} to {dst} was revoked")

        for grant in active:
            if grant.allows(req):
                return grant

        granted_names = ",".join(scope.value for scope in active[0].scopes)
        raise ThreadLinkError(
            "thread_scope_denied",
            f"grant {active[0].grant_id} ({granted_names}) does not allow {req.value}",
        )

    def list_grants(
        self,
        run: str | None = None,
        *,
        include_revoked: bool = False,
        workspace: Path | str | None = None,
    ) -> tuple[ThreadGrant, ...]:
        """List persisted grants, optionally filtered by RUN, revocation state, and WORKSPACE."""
        if not isinstance(include_revoked, bool):
            raise ThreadLinkError("thread_invalid_input", "include_revoked must be a bool")
        run_filter = _validate_run_id(run, "run") if run is not None else None
        ws_filter = normalize_workspace(workspace) if workspace is not None else None

        grants = self._load_all_grants()
        result = [
            item
            for item in grants
            if (include_revoked or not item.revoked)
            and (run_filter is None or item.source_run == run_filter or item.target_run == run_filter)
            and (ws_filter is None or item.workspace == ws_filter)
        ]
        return tuple(result)

    def inbox(self, target_run: str, *, unread_only: bool = False) -> tuple[ThreadPeerMessage, ...]:
        """Read bounded peer inbox messages for TARGET_RUN, newest first."""
        if not isinstance(unread_only, bool):
            raise ThreadLinkError("thread_invalid_input", "unread_only must be a bool")
        dst = _validate_run_id(target_run, "target_run")
        path = self.inbox_path(dst)
        messages = self._parse_inbox(_read_plain_checked(path, self._state_dir))
        if unread_only:
            messages = [msg for msg in messages if not msg.acknowledged]
        return tuple(messages)

    def acknowledge(self, target_run: str, message_ids: Sequence[str]) -> int:
        """Mark specific inbox messages for TARGET_RUN as acknowledged; returns updated count."""
        dst = _validate_run_id(target_run, "target_run")
        if not isinstance(message_ids, Sequence) or isinstance(message_ids, (str, bytes)):
            raise ThreadLinkError("thread_invalid_input", "message_ids must be a sequence of strings")
        if not message_ids:
            return 0
        id_set: set[str] = set()
        for mid in message_ids:
            if not isinstance(mid, str) or not _MESSAGE_ID_RE.fullmatch(mid):
                raise ThreadLinkError("thread_invalid_input", f"invalid message_id: {mid!r}")
            id_set.add(mid)

        path = self.inbox_path(dst)
        _reject_symlink_chain(path, self._state_dir)
        try:
            with owner_file.exclusive(self._inbox_dir, path.name):
                before = _read_plain_checked(path, self._state_dir)
                existing = self._parse_inbox(before)
                updated: list[ThreadPeerMessage] = []
                acked = 0
                for msg in existing:
                    if msg.message_id in id_set and not msg.acknowledged:
                        updated.append(replace(msg, acknowledged=True))
                        acked += 1
                    else:
                        updated.append(msg)
                if acked > 0:
                    owner_file.replace(path, before, self._encode_inbox(updated))
                return acked
        except ThreadLinkError:
            raise
        except (OSError, ValueError) as err:
            raise ThreadLinkError("thread_invalid_input", f"inbox_ack_failed: {err}") from err

    def thread_read(
        self,
        source_run: str,
        target_run: str,
        workspace: Path | str,
        *,
        reader: Callable[[str], Mapping[str, Any] | None] | None = None,
    ) -> dict[str, Any]:
        """Permissioned cross-thread read returning bounded, provenance-tagged summary and messages."""
        grant = self.check_permission(source_run, target_run, workspace, ThreadScope.READ)
        src = grant.source_run
        dst = grant.target_run
        ws = grant.workspace

        summary: dict[str, Any] = {"run": dst, "title": "", "status": "", "active": False}
        messages: list[dict[str, Any]] = []

        if reader is not None:
            raw_target = reader(dst)
            if raw_target is None:
                raise ThreadLinkError("thread_not_found", f"thread {dst} not found")
            if not isinstance(raw_target, Mapping):
                raise ThreadLinkError("thread_invalid_input", "reader must return a mapping")
            title_raw = raw_target.get("title") or raw_target.get("opening") or ""
            summary["title"] = _sanitize_read_value(title_raw, max_chars=240)
            summary["status"] = _sanitize_read_value(raw_target.get("status") or raw_target.get("summary") or "")
            summary["active"] = bool(raw_target.get("active", False))
            raw_messages = raw_target.get("messages")
            if isinstance(raw_messages, Sequence) and not isinstance(raw_messages, (str, bytes)):
                for item in raw_messages[-MAX_READ_MESSAGES:]:
                    if isinstance(item, Mapping):
                        role = _sanitize_read_value(item.get("role") or item.get("source_run") or "thread", max_chars=48)
                        text_raw = str(item.get("body") or item.get("text") or "").strip()
                        if not text_raw:
                            continue
                        clean_text = sanitize_peer_body(text_raw)
                        messages.append({
                            "role": role,
                            "body": clean_text,
                            "framed_body": frame_peer_body(clean_text),
                            "at": _sanitize_read_value(item.get("at") or item.get("sent_at") or "", max_chars=64),
                        })
                    elif isinstance(item, str) and item.strip():
                        clean_text = sanitize_peer_body(item)
                        messages.append({
                            "role": "thread",
                            "body": clean_text,
                            "framed_body": frame_peer_body(clean_text),
                            "at": "",
                        })

        inbox_msgs = self.inbox(dst)[:MAX_READ_MESSAGES]
        inbox_rows = [
            {
                "message_id": msg.message_id,
                "source_run": msg.source_run,
                "role": msg.source_run,
                "scope": msg.scope.value,
                "body": msg.body,
                "framed_body": msg.framed_body,
                "sent_at": msg.sent_at,
                "at": msg.sent_at,
                "acknowledged": msg.acknowledged,
                "delivered_to_runtime": msg.delivered_to_runtime,
                "delivered_seq": msg.delivered_seq,
                "delivery_status": msg.delivery_status,
            }
            for msg in inbox_msgs
        ]
        recent_turns = read_target_journal(self.state_dir, dst) if (reader is None or not messages) else []
        if not messages and inbox_rows:
            messages = [
                {
                    "message_id": row["message_id"],
                    "role": row["role"],
                    "scope": row["scope"],
                    "body": row["body"],
                    "framed_body": row["framed_body"],
                    "at": row["at"],
                }
                for row in inbox_rows
            ]
        summary["inbox_count"] = len(inbox_msgs)
        summary["unread_count"] = sum(1 for msg in inbox_msgs if not msg.acknowledged)
        summary["recent_turn_count"] = len(recent_turns)

        return {
            "source_run": src,
            "target_run": dst,
            "workspace": ws,
            "grant_id": grant.grant_id,
            "scope": ThreadScope.READ.value,
            "summary": summary,
            "recent_turns": recent_turns,
            "inbox": inbox_rows,
            "messages": messages[:MAX_READ_MESSAGES],
        }

    def thread_send(
        self,
        source_run: str,
        target_run: str,
        workspace: Path | str,
        body: str,
        *,
        steer: bool = False,
        deliver: Callable[..., Mapping[str, Any] | None] | None = None,
        live_deliver: bool = True,
    ) -> ThreadPeerMessage:
        """Permissioned cross-thread peer send (`message` or `steer`), live-delivered and persisted."""
        if not isinstance(steer, bool):
            raise ThreadLinkError("thread_invalid_input", "steer must be a bool")
        if not isinstance(live_deliver, bool):
            raise ThreadLinkError("thread_invalid_input", "live_deliver must be a bool")
        if deliver is not None and not callable(deliver):
            raise ThreadLinkError("thread_invalid_input", "deliver must be callable or None")
        required = ThreadScope.STEER if steer else ThreadScope.MESSAGE
        grant = self.check_permission(source_run, target_run, workspace, required)
        clean_body = sanitize_peer_body(body)
        message_id = f"tm_{uuid4().hex[:12]}"
        operation_id = _operation_id(grant.grant_id, message_id)
        framed_delivery = format_peer_delivery(grant.source_run, grant.grant_id, required, clean_body)

        if deliver is not None:
            raw_delivery = deliver(self._state_dir, grant.target_run, operation_id, framed_delivery, steer=steer)
        elif live_deliver:
            raw_delivery = deliver_to_runtime(
                self._state_dir, grant.target_run, operation_id, framed_delivery, steer=steer
            )
        else:
            raw_delivery = {"delivered": False, "status": "inbox_only"}
        delivered_to_runtime, delivered_seq, delivery_status = _parse_delivery_receipt(raw_delivery)

        message = ThreadPeerMessage(
            message_id=message_id,
            source_run=grant.source_run,
            target_run=grant.target_run,
            scope=required,
            body=clean_body,
            sent_at=_now_iso(),
            grant_id=grant.grant_id,
            acknowledged=False,
            delivered_to_runtime=delivered_to_runtime,
            delivered_seq=delivered_seq,
            delivery_status=delivery_status,
        )

        path = self.inbox_path(grant.target_run)
        _reject_symlink_chain(path, self._state_dir)
        try:
            with owner_file.exclusive(self._inbox_dir, path.name):
                before = _read_plain_checked(path, self._state_dir)
                existing = self._parse_inbox(before)
                retained = [message, *existing][: self._max_inbox_messages]
                owner_file.replace(path, before, self._encode_inbox(retained))
        except ThreadLinkError:
            raise
        except (OSError, ValueError) as err:
            raise ThreadLinkError("thread_invalid_input", f"inbox_write_failed: {err}") from err
        return message

    def summarize_threads(
        self,
        current_run: str,
        workspace: Path | str,
        known_runs: Sequence[Mapping[str, Any]] = (),
    ) -> tuple[ThreadSummary, ...]:
        """Build `ThreadSummary` entries for known and linked threads in WORKSPACE."""
        here = _validate_run_id(current_run, "current_run")
        ws = normalize_workspace(workspace)
        active_grants = self.list_grants(include_revoked=False, workspace=ws)

        meta_by_run: dict[str, Mapping[str, Any]] = {}
        ordered_runs: list[str] = []
        for entry in known_runs:
            if not isinstance(entry, Mapping):
                continue
            raw_run = entry.get("run") or entry.get("id")
            if isinstance(raw_run, str) and raw_run.strip():
                try:
                    rid = _validate_run_id(raw_run)
                except ThreadLinkError:
                    continue
                if rid not in meta_by_run:
                    ordered_runs.append(rid)
                meta_by_run[rid] = entry

        for grant in active_grants:
            for rid in (grant.source_run, grant.target_run):
                if rid not in meta_by_run and rid not in ordered_runs:
                    ordered_runs.append(rid)

        summaries: list[ThreadSummary] = []
        for rid in ordered_runs:
            meta = meta_by_run.get(rid, {})
            inbound = sum(1 for g in active_grants if g.target_run == rid)
            outbound = sum(1 for g in active_grants if g.source_run == rid)
            from_here = next((g for g in active_grants if g.source_run == here and g.target_run == rid), None)
            to_here = next((g for g in active_grants if g.source_run == rid and g.target_run == here), None)
            unread = len(self.inbox(rid, unread_only=True))
            summaries.append(
                ThreadSummary(
                    run=rid,
                    title=_sanitize_read_value(meta.get("title") or meta.get("opening") or "", max_chars=120),
                    workspace=ws,
                    active=bool(meta.get("active", False)),
                    inbound_links=inbound,
                    outbound_links=outbound,
                    unread_messages=unread,
                    scopes_from_here=tuple(s.value for s in from_here.scopes) if from_here else (),
                    scopes_to_here=tuple(s.value for s in to_here.scopes) if to_here else (),
                )
            )
        return tuple(summaries)


_HELP_USAGE: Final = "/thread [links|link RUN [read|message|steer] [--both]|unlink RUN|inbox|send RUN MESSAGE|read RUN]"


def _format_links_text(current_run: str, grants: Sequence[ThreadGrant], unread_count: int) -> str:
    header = f"Thread links · {current_run} · {len(grants)} active · {unread_count} unread"
    if not grants:
        return f"{header}\nNone"
    rows = []
    for item in grants:
        arrow = "→" if item.source_run == current_run else "←"
        peer = item.target_run if item.source_run == current_run else item.source_run
        scopes = ",".join(s.value for s in item.scopes)
        rows.append(f"{arrow} {peer} · {scopes} · {item.grant_id}")
    return "\n".join([header, *rows])


def _format_inbox_text(current_run: str, messages: Sequence[ThreadPeerMessage]) -> str:
    unread = sum(1 for m in messages if not m.acknowledged)
    header = f"Thread inbox · {current_run} · {len(messages)} total · {unread} unread"
    if not messages:
        return f"{header}\nEmpty"
    blocks = [header]
    for msg in messages:
        state = "read" if msg.acknowledged else "unread"
        blocks.append(f"{msg.source_run} · {msg.scope.value} · {state} · {msg.message_id}\n{msg.framed_body}")
    return "\n".join(blocks)


def _parse_send_tail(rest: str) -> tuple[str, bool, str]:
    """Parse `<target_run> [--steer] <message>` while preserving message spacing."""
    trimmed = rest.lstrip()
    if not trimmed:
        raise ThreadLinkError("thread_invalid_input", "usage: /thread send RUN MESSAGE")
    parts = trimmed.split(maxsplit=1)
    target_run = _validate_run_id(parts[0], "target_run")
    if len(parts) < 2 or not parts[1].strip():
        raise ThreadLinkError("thread_invalid_input", "usage: /thread send RUN MESSAGE")
    remainder = parts[1].lstrip()
    steer = False
    if remainder.startswith("--steer ") or remainder == "--steer":
        steer = True
        remainder = remainder[len("--steer") :].lstrip()
    if not remainder:
        raise ThreadLinkError("thread_invalid_input", "usage: /thread send RUN MESSAGE")
    return target_run, steer, remainder


def _known_run_reader(known_runs: Sequence[Mapping[str, Any]]) -> Callable[[str], Mapping[str, Any] | None] | None:
    if not known_runs:
        return None
    index: dict[str, Mapping[str, Any]] = {}
    for entry in known_runs:
        if not isinstance(entry, Mapping):
            continue
        rid = entry.get("run") or entry.get("id")
        if isinstance(rid, str) and rid.strip():
            index[rid.strip()] = entry

    def _read(target_run: str) -> Mapping[str, Any] | None:
        return index.get(target_run)

    return _read


def _format_send_receipt_text(target_run: str, receipt: ThreadPeerMessage) -> str:
    if receipt.delivered_to_runtime:
        if receipt.delivered_seq is not None:
            return f"Delivered to {target_run} (seq {receipt.delivered_seq})"
        return f"Delivered to {target_run}"
    if receipt.delivery_status == "inbox_only":
        return f"Queued in {target_run} inbox (target offline)"
    reason = receipt.delivery_status.removeprefix("refused:")
    return f"Saved to inbox · live delivery refused ({reason})"


def handle_thread_command(
    raw_args: str,
    *,
    state_dir: Path,
    current_run: str,
    workspace: Path,
    known_runs: Sequence[Mapping[str, Any]] = (),
    is_viewer: bool = False,
    deliver: Callable[..., Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Owner-only `/thread` command handler for cross-thread grants, reads, and peer messages."""
    if is_viewer:
        raise ThreadLinkError("thread_owner_required", "owner session required")
    if not isinstance(raw_args, str):
        raise ThreadLinkError("thread_invalid_input", "arguments must be text")
    here = _validate_run_id(current_run, "current_run")
    ws = normalize_workspace(workspace)
    store = ThreadLinkStore(state_dir)

    stripped = raw_args.strip()
    if not stripped:
        subcommand, tail = "links", ""
    else:
        head, _, tail = stripped.partition(" ")
        subcommand = head.lower()

    if subcommand == "help":
        if tail.strip():
            raise ThreadLinkError("thread_invalid_input", f"usage: {_HELP_USAGE}")
        return {"action": "help", "text": _HELP_USAGE}

    if subcommand == "links":
        if tail.strip():
            raise ThreadLinkError("thread_invalid_input", "usage: /thread links")
        grants = store.list_grants(here, include_revoked=False, workspace=ws)
        unread = len(store.inbox(here, unread_only=True))
        return {
            "action": "links",
            "current_run": here,
            "grants": [g.to_dict() for g in grants],
            "unread_count": unread,
            "text": _format_links_text(here, grants, unread),
        }

    if subcommand == "link":
        try:
            tokens = shlex.split(tail)
        except ValueError as err:
            raise ThreadLinkError("thread_invalid_input", "invalid link arguments") from err
        if not tokens:
            raise ThreadLinkError("thread_invalid_input", "usage: /thread link RUN [read|message|steer] [--both]")
        target_run = _validate_run_id(tokens[0], "target_run")
        both = False
        scope_tokens: list[str] = []
        for token in tokens[1:]:
            if token == "--both":
                if both:
                    raise ThreadLinkError("thread_invalid_input", "duplicate --both flag")
                both = True
            elif token.startswith("-"):
                raise ThreadLinkError("thread_invalid_input", f"unknown flag: {visible(token[:32])}")
            else:
                scope_tokens.append(token)
        if len(scope_tokens) > 1:
            raise ThreadLinkError("thread_invalid_input", "usage: /thread link RUN [read|message|steer] [--both]")
        scope = ThreadScope.parse(scope_tokens[0]) if scope_tokens else ThreadScope.READ
        created = store.grant(here, target_run, ws, (scope,), bidirectional=both)
        direction = "↔" if both else "→"
        text = f"Linked · {here} {direction} {target_run} · {scope.value}"
        return {
            "action": "link",
            "grants": [g.to_dict() for g in created],
            "bidirectional": both,
            "text": text,
        }

    if subcommand == "unlink":
        try:
            tokens = shlex.split(tail)
        except ValueError as err:
            raise ThreadLinkError("thread_invalid_input", "invalid unlink arguments") from err
        if len(tokens) != 1:
            raise ThreadLinkError("thread_invalid_input", "usage: /thread unlink RUN")
        target_run = _validate_run_id(tokens[0], "target_run")
        revoked = store.revoke(here, target_run, both_directions=True, workspace=ws)
        status = f"Unlinked · {target_run} · {revoked} revoked" if revoked else f"No active link · {target_run}"
        return {
            "action": "unlink",
            "target_run": target_run,
            "revoked": revoked,
            "text": status,
        }

    if subcommand == "inbox":
        if tail.strip():
            raise ThreadLinkError("thread_invalid_input", "usage: /thread inbox")
        messages = store.inbox(here)
        unread = sum(1 for m in messages if not m.acknowledged)
        return {
            "action": "inbox",
            "current_run": here,
            "messages": [m.to_dict() for m in messages],
            "unread_count": unread,
            "text": _format_inbox_text(here, messages),
        }

    if subcommand == "send":
        target_run, steer, body = _parse_send_tail(tail)
        receipt = store.thread_send(here, target_run, ws, body, steer=steer, deliver=deliver)
        text = _format_send_receipt_text(target_run, receipt)
        return {
            "action": "send",
            "message": receipt.to_dict(),
            "delivered_to_runtime": receipt.delivered_to_runtime,
            "delivered_seq": receipt.delivered_seq,
            "delivery_status": receipt.delivery_status,
            "text": text,
        }

    if subcommand == "read":
        try:
            tokens = shlex.split(tail)
        except ValueError as err:
            raise ThreadLinkError("thread_invalid_input", "invalid read arguments") from err
        if len(tokens) != 1:
            raise ThreadLinkError("thread_invalid_input", "usage: /thread read RUN")
        target_run = _validate_run_id(tokens[0], "target_run")
        payload = store.thread_read(here, target_run, ws, reader=_known_run_reader(known_runs))
        summary = payload["summary"]
        title = summary.get("title") or target_run
        header = f"Thread read · {target_run} · {title} · {payload['grant_id']}"
        lines = [header]
        if summary.get("status"):
            lines.append(f"Status · {summary['status']}")
        recent_turns = payload.get("recent_turns") or []
        if recent_turns:
            lines.append(f"Recent turns ({len(recent_turns)})")
            for turn in recent_turns:
                lines.append(f"#{turn['seq']} · {turn['role']} · {turn['kind']}\n{_quote_lines(turn['text'])}")
        reader_messages = [item for item in payload["messages"] if "message_id" not in item]
        for item in reader_messages:
            lines.append(f"{item['role']}\n{item['framed_body']}")
        inbox_rows = payload.get("inbox") or []
        if inbox_rows:
            lines.append(f"Peer inbox ({len(inbox_rows)})")
            for item in inbox_rows:
                state = "read" if item.get("acknowledged") else "unread"
                lines.append(
                    f"{item['source_run']} · {item['scope']} · {state} · {item['message_id']}\n{item['framed_body']}"
                )
        return {
            "action": "read",
            "data": payload,
            "text": "\n".join(lines),
        }

    raise ThreadLinkError("thread_invalid_input", f"unknown subcommand: {visible(subcommand[:32])}")
