"""Scoped interaction preferences (SUB-301) and local usefulness evaluator (SUB-303).

This module enforces two strict boundaries:

1. **Scoped Interaction Preferences (`PreferenceStore`)**:
   Only presentation and interaction domains (`timing`, `length`, `ordering`,
   `density`, `placement`, `reporting_units`, `display_mode`) may be stored or
   resolved. Any attempt
   to store authority, grant, spending, execution, or routing keys raises
   ``PreferenceAuthorityForbiddenError``. Preferences resolve deterministically
   via ``accessibility_pin > human_pin > explicit_correction > project_setting >
   user_default > adapted_suggestion`` (with ``adapted_suggestion`` applied ONLY
   when ``adaptation_opt_in=True``, ``adaptation_paused=False``, and no fixed
   override exists). Namespaces are strictly isolated per ``project_id``, with
   ``0o600`` atomic JSON persistence, immutable revision history, ``undo()``,
   ``pause_adaptation()``, and ``reset_project()``.

2. **Local Usefulness Evaluator (`UsefulnessStudyStore`, `evaluate_matched_arms`)**:
   Works 100% offline with voluntary reporting OFF (zero network imports or
   transmissions). Strictly rejects raw media and full transcript payloads.
   Compares matched arms strictly by shared ``task_id`` (flagging unmatched
   tasks) and emits at most one reversible ``display_mode`` suggestion only when
   clearly supported without regressing decision quality or increasing the
   unresolved rate; otherwise returns ``keep_baseline`` with an explicit
   uncertainty reason.
"""

from __future__ import annotations

import contextlib
import errno
import json
import math
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

__all__ = [
    "ALLOWED_PREFERENCE_DOMAINS",
    "FIXED_OVERRIDE_LAYERS",
    "PRECEDENCE_ORDER",
    "PREFERENCE_STORE_SCHEMA",
    "SYSTEM_DEFAULT_PREFERENCES",
    "USEFULNESS_STORE_SCHEMA",
    "DisplaySuggestion",
    "EffectivePreference",
    "MatchedTaskDelta",
    "PreferenceAuthorityForbiddenError",
    "PreferenceError",
    "PreferenceLayer",
    "PreferenceRevision",
    "PreferenceStorageError",
    "PreferenceStore",
    "PreferenceValidationError",
    "SessionOutcomeRecord",
    "StudyOptInRequiredError",
    "UsefulnessError",
    "UsefulnessEvaluation",
    "UsefulnessPrivacyError",
    "UsefulnessStudyStore",
    "apply_display_suggestion",
    "evaluate_matched_arms",
    "validate_preference_key_value",
]

from .limits import LIMITS

PREFERENCE_STORE_SCHEMA = "synth.interaction-preferences.v1"
USEFULNESS_STORE_SCHEMA = "synth.usefulness-study.v1"

_MAX_STORE_BYTES = LIMITS.preference_store_bytes
_MAX_REF_CHARS = LIMITS.preference_reference_chars
_MAX_REASON_CHARS = LIMITS.preference_reason_chars
_EPSILON = 1e-12

ALLOWED_PREFERENCE_DOMAINS: dict[str, tuple[str, ...]] = {
    "timing": ("quiet", "batch", "ask_now"),
    "length": ("concise", "standard", "detailed"),
    "ordering": ("comparison_first", "summary_first", "evidence_first"),
    "density": ("compact", "comfortable"),
    "placement": ("floating", "tiled", "inline"),
    "reporting_units": ("original", "thousands", "millions"),
    "display_mode": ("text", "chart", "paired"),
}

SYSTEM_DEFAULT_PREFERENCES: dict[str, str] = {
    "timing": "batch",
    "length": "standard",
    "ordering": "summary_first",
    "density": "comfortable",
    "placement": "tiled",
    "reporting_units": "original",
    "display_mode": "text",
}

_FORBIDDEN_AUTHORITY_TOKENS: frozenset[str] = frozenset(
    {
        "admin",
        "allowlist",
        "approval",
        "approvals",
        "approve",
        "auth",
        "authority",
        "autonomy",
        "billing",
        "budget",
        "cap",
        "capability",
        "capabilities",
        "command",
        "commands",
        "cost",
        "credential",
        "credentials",
        "delete",
        "docker",
        "egress",
        "escalate",
        "escalation",
        "exec",
        "execute",
        "execution",
        "filesystem",
        "grant",
        "grants",
        "guard",
        "limit",
        "limits",
        "model",
        "models",
        "network",
        "payment",
        "permission",
        "permissions",
        "policy",
        "privilege",
        "privileges",
        "provider",
        "providers",
        "quota",
        "route",
        "router",
        "routing",
        "sandbox",
        "scope",
        "secret",
        "secrets",
        "shell",
        "spawn",
        "spend",
        "spending",
        "subagent",
        "sudo",
        "token",
        "tokens",
        "tool",
        "tools",
        "usd",
        "write",
    }
)

_KEY_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")

_FORBIDDEN_STUDY_FIELDS: frozenset[str] = frozenset(
    {
        "attachment",
        "attachments",
        "audio",
        "audio_bytes",
        "binary",
        "blob",
        "chat_log",
        "conversation",
        "file_content",
        "file_contents",
        "full_transcript",
        "image",
        "image_bytes",
        "image_data",
        "media",
        "messages",
        "prompt",
        "prompt_text",
        "raw_media",
        "raw_output",
        "raw_payload",
        "raw_prompt",
        "raw_response",
        "raw_transcript",
        "recording",
        "response_text",
        "screen_capture",
        "screenshot",
        "screenshots",
        "stderr",
        "stdout",
        "transcript",
        "transcript_text",
        "video",
        "video_bytes",
    }
)

_MEDIA_DATA_URI_RE = re.compile(
    r"data:(?:image|audio|video|application/octet-stream)[;/]",
    re.IGNORECASE,
)

_RECORD_EXPECTED_FIELDS: frozenset[str] = frozenset(
    {
        "arm_id",
        "task_id",
        "goal_ref",
        "evidence_ref",
        "view_revision",
        "display_mode",
        "decision_correct",
        "active_human_seconds",
        "interruption_count",
        "rework_count",
        "unresolved",
        "user_corrected",
        "tokens_used",
    }
)


class PreferenceLayer(StrEnum):
    """Deterministic precedence layers for scoped interaction preferences."""

    ACCESSIBILITY_PIN = "accessibility_pin"
    HUMAN_PIN = "human_pin"
    EXPLICIT_CORRECTION = "explicit_correction"
    PROJECT_SETTING = "project_setting"
    USER_DEFAULT = "user_default"
    ADAPTED_SUGGESTION = "adapted_suggestion"
    SYSTEM_DEFAULT = "system_default"
    # Read-only provenance of a default restored by an undo or a project reset (never writable).
    UNDO = "undo"
    RESET = "reset"


PRECEDENCE_ORDER: tuple[PreferenceLayer, ...] = (
    PreferenceLayer.ACCESSIBILITY_PIN,
    PreferenceLayer.HUMAN_PIN,
    PreferenceLayer.EXPLICIT_CORRECTION,
    PreferenceLayer.PROJECT_SETTING,
    PreferenceLayer.USER_DEFAULT,
    PreferenceLayer.ADAPTED_SUGGESTION,
)

FIXED_OVERRIDE_LAYERS: frozenset[PreferenceLayer] = frozenset(
    {
        PreferenceLayer.ACCESSIBILITY_PIN,
        PreferenceLayer.HUMAN_PIN,
        PreferenceLayer.EXPLICIT_CORRECTION,
        PreferenceLayer.PROJECT_SETTING,
        PreferenceLayer.USER_DEFAULT,
    }
)

_WRITABLE_LAYERS: frozenset[PreferenceLayer] = frozenset(PRECEDENCE_ORDER)
_RESTORING_ACTIONS: dict[str, PreferenceLayer] = {
    "undo": PreferenceLayer.UNDO,
    "reset_project": PreferenceLayer.RESET,
}


class PreferenceError(ValueError):
    """Base typed error for scoped interaction preference operations."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class PreferenceValidationError(PreferenceError):
    """Raised when a preference key, layer, project id, or value is invalid."""


class PreferenceAuthorityForbiddenError(PreferenceValidationError):
    """Raised when an authority, grant, spending, execution, or routing key is supplied."""

    def __init__(self, key: str, detail: str | None = None) -> None:
        self.key = key
        message = detail or (
            f"preference key {key!r} belongs to a forbidden authority/grant/spending/execution/routing domain"
        )
        super().__init__("preference_authority_forbidden", message)


class PreferenceStorageError(PreferenceError):
    """Raised when preference persistence encounters an invalid, symlinked, or corrupt store."""


class UsefulnessError(ValueError):
    """Base typed error for local usefulness study operations."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class StudyOptInRequiredError(UsefulnessError):
    """Raised when recording usefulness outcomes without explicit local opt-in."""

    def __init__(self, detail: str = "usefulness study requires explicit local opt-in") -> None:
        super().__init__("study_opt_in_required", detail)


class UsefulnessPrivacyError(UsefulnessError):
    """Raised when raw media or full transcript fields/payloads are supplied."""

    def __init__(self, detail: str) -> None:
        super().__init__("usefulness_privacy_forbidden", detail)


# ---------------------------------------------------------------- helpers


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _reject_json_constant(token: str) -> Any:
    raise PreferenceStorageError("store_corrupt", f"disallowed JSON constant {token!r}")


def _fsync_directory(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    dir_fd = os.open(directory, flags)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _validate_parent_dir(directory: Path, *, create: bool) -> Path:
    try:
        info = os.lstat(directory)
    except FileNotFoundError:
        if not create:
            raise
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = os.lstat(directory)
    except OSError as error:
        raise PreferenceStorageError("store_unreadable", f"unable to inspect directory: {error}") from error
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise PreferenceStorageError("store_path_invalid", "storage parent must be a real directory")
    return directory


def _read_regular_json(path: Path) -> dict[str, Any] | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise PreferenceStorageError("store_symlink_refused", "store path must not be a symlink") from error
        raise PreferenceStorageError("store_unreadable", f"unable to open store: {error}") from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PreferenceStorageError("store_not_regular", "store path must be a regular file")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(_MAX_STORE_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _MAX_STORE_BYTES:
        raise PreferenceStorageError("store_corrupt", "store file exceeds maximum allowed size")
    try:
        parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PreferenceStorageError("store_corrupt", f"invalid JSON in store: {error}") from error
    if not isinstance(parsed, dict):
        raise PreferenceStorageError("store_corrupt", "store root must be a JSON object")
    return parsed


def _atomic_write_json_0600(path: Path, payload: Mapping[str, Any]) -> None:
    parent = _validate_parent_dir(path.parent, create=True)
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        existing = None
    except OSError as error:
        raise PreferenceStorageError("store_unreadable", f"unable to inspect store path: {error}") from error
    if existing is not None:
        if stat.S_ISLNK(existing.st_mode):
            raise PreferenceStorageError("store_symlink_refused", "store path must not be a symlink")
        if not stat.S_ISREG(existing.st_mode):
            raise PreferenceStorageError("store_not_regular", "store path must be a regular file")
    encoded = (json.dumps(payload, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
    tmp_path = parent / f".{path.name}.{uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(tmp_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
        _fsync_directory(parent)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_path)
        raise


def _require_project_id(project_id: str) -> str:
    if not isinstance(project_id, str) or not project_id.strip() or "\x00" in project_id:
        raise PreferenceValidationError("invalid_project_id", "project_id must be a non-empty string")
    return project_id.strip()


def _require_reason(reason: str) -> str:
    if not isinstance(reason, str) or "\x00" in reason:
        raise PreferenceValidationError("invalid_reason", "reason must be a string without NUL bytes")
    if len(reason) > _MAX_REASON_CHARS:
        raise PreferenceValidationError(
            "invalid_reason",
            f"reason exceeds {_MAX_REASON_CHARS} characters",
        )
    return reason


def _is_forbidden_authority_key(key: str) -> bool:
    normalized = key.strip().lower()
    if normalized in _FORBIDDEN_AUTHORITY_TOKENS:
        return True
    tokens = [tok for tok in _KEY_TOKEN_SPLIT_RE.split(normalized) if tok]
    if any(tok in _FORBIDDEN_AUTHORITY_TOKENS for tok in tokens):
        return True
    return any(
        fragment in normalized
        for fragment in ("authority", "grant", "spend", "budget", "exec", "rout", "permiss", "approv", "sandbox")
    )


def validate_preference_key(key: str) -> str:
    """Validate that ``key`` belongs exclusively to the allowed interaction preference domains."""
    if not isinstance(key, str) or not key.strip() or "\x00" in key:
        raise PreferenceValidationError("invalid_key", "preference key must be a non-empty string")
    normalized = key.strip()
    if normalized in ALLOWED_PREFERENCE_DOMAINS:
        return normalized
    if _is_forbidden_authority_key(normalized):
        raise PreferenceAuthorityForbiddenError(normalized)
    raise PreferenceValidationError(
        "unknown_preference_key",
        f"unsupported preference key {normalized!r}; allowed keys: {', '.join(sorted(ALLOWED_PREFERENCE_DOMAINS))}",
    )


def validate_preference_key_value(key: str, value: str) -> tuple[str, str]:
    """Validate both preference ``key`` and enum ``value`` against allowed domains."""
    normalized_key = validate_preference_key(key)
    allowed_values = ALLOWED_PREFERENCE_DOMAINS[normalized_key]
    if not isinstance(value, str) or value not in allowed_values:
        raise PreferenceValidationError(
            "invalid_preference_value",
            f"invalid value {value!r} for {normalized_key!r}; allowed: {', '.join(allowed_values)}",
        )
    return normalized_key, value


def _parse_writable_layer(layer: PreferenceLayer | str) -> PreferenceLayer:
    if isinstance(layer, PreferenceLayer):
        parsed = layer
    elif isinstance(layer, str):
        try:
            parsed = PreferenceLayer(layer)
        except ValueError as error:
            raise PreferenceValidationError("invalid_layer", f"unknown preference layer {layer!r}") from error
    else:
        raise PreferenceValidationError("invalid_layer", "preference layer must be a string or PreferenceLayer")
    if parsed not in _WRITABLE_LAYERS:
        raise PreferenceValidationError(
            "layer_not_writable",
            f"preference layer {parsed.value!r} is read-only",
        )
    return parsed


# ---------------------------------------------------------------- SUB-301


@dataclass(frozen=True, slots=True)
class EffectivePreference:
    """Resolved interaction preference with full provenance."""

    key: str
    value: str
    source_layer: PreferenceLayer
    revision: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "value": self.value,
            "source_layer": self.source_layer.value,
            "revision": self.revision,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class PreferenceRevision:
    """Immutable audit revision recorded for every project-scoped preference mutation."""

    revision: int
    project_id: str
    action: str
    timestamp_utc: str
    reason: str
    key: str | None = None
    layer: str | None = None
    value: str | None = None
    restored_from_revision: int | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "revision": self.revision,
            "project_id": self.project_id,
            "action": self.action,
            "timestamp_utc": self.timestamp_utc,
            "reason": self.reason,
        }
        if self.key is not None:
            payload["key"] = self.key
        if self.layer is not None:
            payload["layer"] = self.layer
        if self.value is not None:
            payload["value"] = self.value
        if self.restored_from_revision is not None:
            payload["restored_from_revision"] = self.restored_from_revision
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> PreferenceRevision:
        return cls(
            revision=int(raw["revision"]),
            project_id=str(raw["project_id"]),
            action=str(raw["action"]),
            timestamp_utc=str(raw["timestamp_utc"]),
            reason=str(raw.get("reason", "")),
            key=None if raw.get("key") is None else str(raw["key"]),
            layer=None if raw.get("layer") is None else str(raw["layer"]),
            value=None if raw.get("value") is None else str(raw["value"]),
            restored_from_revision=(
                None if raw.get("restored_from_revision") is None else int(raw["restored_from_revision"])
            ),
        )


def _empty_project_snapshot() -> dict[str, Any]:
    return {
        "revision": 0,
        "adaptation_opt_in": False,
        "adaptation_paused": False,
        "layers": {},
    }


def _clone_snapshot(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    cloned_layers: dict[str, dict[str, dict[str, Any]]] = {}
    raw_layers = snapshot.get("layers", {})
    if isinstance(raw_layers, Mapping):
        for layer_name, entries in raw_layers.items():
            if not isinstance(entries, Mapping):
                continue
            copied_entries: dict[str, dict[str, Any]] = {}
            for pref_key, entry in entries.items():
                if isinstance(entry, Mapping):
                    copied_entries[str(pref_key)] = {
                        "value": str(entry["value"]),
                        "revision": int(entry["revision"]),
                        "reason": str(entry.get("reason", "")),
                    }
            if copied_entries:
                cloned_layers[str(layer_name)] = copied_entries
    return {
        "revision": int(snapshot.get("revision", 0)),
        "adaptation_opt_in": bool(snapshot.get("adaptation_opt_in", False)),
        "adaptation_paused": bool(snapshot.get("adaptation_paused", False)),
        "layers": cloned_layers,
    }


class PreferenceStore:
    """Project-isolated scoped interaction preference store with ``0o600`` atomic persistence."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._projects: dict[str, dict[str, Any]] = {}
        self._load()

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> None:
        raw = _read_regular_json(self._path)
        if raw is None:
            self._projects = {}
            return
        if raw.get("schema") != PREFERENCE_STORE_SCHEMA:
            raise PreferenceStorageError(
                "store_schema_mismatch",
                f"expected schema {PREFERENCE_STORE_SCHEMA!r}, got {raw.get('schema')!r}",
            )
        raw_projects = raw.get("projects")
        if not isinstance(raw_projects, Mapping):
            raise PreferenceStorageError("store_corrupt", "projects field must be a JSON object")
        loaded: dict[str, dict[str, Any]] = {}
        for project_id, state in raw_projects.items():
            pid = _require_project_id(str(project_id))
            if not isinstance(state, Mapping):
                raise PreferenceStorageError("store_corrupt", f"project {pid!r} state must be a JSON object")
            raw_stack = state.get("undo_stack")
            if not isinstance(raw_stack, list) or not raw_stack:
                raise PreferenceStorageError("store_corrupt", f"project {pid!r} missing undo_stack")
            undo_stack = [_clone_snapshot(snap) for snap in raw_stack]
            # Revalidate every stored preference key/value on load to preserve boundaries.
            for snap in undo_stack:
                for layer_name, entries in snap["layers"].items():
                    _parse_writable_layer(layer_name)
                    for pref_key, entry in entries.items():
                        validate_preference_key_value(pref_key, entry["value"])
            raw_revs = state.get("revisions", [])
            if not isinstance(raw_revs, list):
                raise PreferenceStorageError("store_corrupt", f"project {pid!r} revisions must be a list")
            revisions = [PreferenceRevision.from_dict(item) for item in raw_revs]
            next_revision = int(state.get("next_revision", len(revisions) + 1))
            loaded[pid] = {
                "next_revision": next_revision,
                "undo_stack": undo_stack,
                "revisions": revisions,
            }
        self._projects = loaded

    def _save(self) -> None:
        serialized_projects: dict[str, Any] = {}
        for pid in sorted(self._projects):
            state = self._projects[pid]
            serialized_projects[pid] = {
                "next_revision": state["next_revision"],
                "undo_stack": [_clone_snapshot(snap) for snap in state["undo_stack"]],
                "revisions": [rev.to_dict() for rev in state["revisions"]],
            }
        payload = {
            "schema": PREFERENCE_STORE_SCHEMA,
            "projects": serialized_projects,
        }
        _atomic_write_json_0600(self._path, payload)

    def _ensure_project(self, project_id: str) -> dict[str, Any]:
        pid = _require_project_id(project_id)
        if pid not in self._projects:
            self._projects[pid] = {
                "next_revision": 1,
                "undo_stack": [_empty_project_snapshot()],
                "revisions": [],
            }
        return self._projects[pid]

    def _current_snapshot(self, project_id: str) -> dict[str, Any]:
        pid = _require_project_id(project_id)
        state = self._projects.get(pid)
        if state is None:
            return _empty_project_snapshot()
        return state["undo_stack"][-1]

    def list_projects(self) -> tuple[str, ...]:
        """Return sorted project IDs present in this store."""
        return tuple(sorted(self._projects))

    def is_adaptation_opt_in(self, project_id: str) -> bool:
        """Whether ``adapted_suggestion`` is explicitly opted in for ``project_id``."""
        return bool(self._current_snapshot(project_id)["adaptation_opt_in"])

    def is_adaptation_paused(self, project_id: str) -> bool:
        """Whether adaptation is currently paused for ``project_id``."""
        return bool(self._current_snapshot(project_id)["adaptation_paused"])

    def set_preference(
        self,
        project_id: str,
        key: str,
        value: str,
        *,
        layer: PreferenceLayer | str = PreferenceLayer.PROJECT_SETTING,
        reason: str = "",
    ) -> PreferenceRevision:
        """Set a scoped interaction preference in a specific precedence layer for ``project_id``."""
        pid = _require_project_id(project_id)
        pref_key, pref_value = validate_preference_key_value(key, value)
        parsed_layer = _parse_writable_layer(layer)
        clean_reason = _require_reason(reason)

        state = self._ensure_project(pid)
        rev_num = int(state["next_revision"])
        next_snap = _clone_snapshot(state["undo_stack"][-1])
        next_snap["revision"] = rev_num
        layer_entries = next_snap["layers"].setdefault(parsed_layer.value, {})
        layer_entries[pref_key] = {
            "value": pref_value,
            "revision": rev_num,
            "reason": clean_reason or f"set {pref_key}={pref_value} in {parsed_layer.value}",
        }

        revision = PreferenceRevision(
            revision=rev_num,
            project_id=pid,
            action="set",
            timestamp_utc=_utc_now(),
            reason=clean_reason or f"set {pref_key}={pref_value} in {parsed_layer.value}",
            key=pref_key,
            layer=parsed_layer.value,
            value=pref_value,
        )
        state["next_revision"] = rev_num + 1
        state["undo_stack"].append(next_snap)
        state["revisions"].append(revision)
        self._save()
        return revision

    def clear_preference(
        self,
        project_id: str,
        key: str,
        *,
        layer: PreferenceLayer | str,
        reason: str = "",
    ) -> PreferenceRevision:
        """Remove a preference override from a specific layer for ``project_id``."""
        pid = _require_project_id(project_id)
        pref_key = validate_preference_key(key)
        parsed_layer = _parse_writable_layer(layer)
        clean_reason = _require_reason(reason)

        state = self._ensure_project(pid)
        rev_num = int(state["next_revision"])
        next_snap = _clone_snapshot(state["undo_stack"][-1])
        next_snap["revision"] = rev_num
        layer_entries = next_snap["layers"].get(parsed_layer.value)
        if layer_entries is not None:
            layer_entries.pop(pref_key, None)
            if not layer_entries:
                next_snap["layers"].pop(parsed_layer.value, None)

        revision = PreferenceRevision(
            revision=rev_num,
            project_id=pid,
            action="clear",
            timestamp_utc=_utc_now(),
            reason=clean_reason or f"clear {pref_key} from {parsed_layer.value}",
            key=pref_key,
            layer=parsed_layer.value,
        )
        state["next_revision"] = rev_num + 1
        state["undo_stack"].append(next_snap)
        state["revisions"].append(revision)
        self._save()
        return revision

    def set_adaptation_opt_in(
        self,
        project_id: str,
        opt_in: bool,
        *,
        reason: str = "",
    ) -> PreferenceRevision:
        """Explicitly enable or disable ``adapted_suggestion`` evaluation for ``project_id``."""
        if type(opt_in) is not bool:
            raise PreferenceValidationError("invalid_flag", "opt_in must be a boolean")
        pid = _require_project_id(project_id)
        clean_reason = _require_reason(reason)

        state = self._ensure_project(pid)
        rev_num = int(state["next_revision"])
        next_snap = _clone_snapshot(state["undo_stack"][-1])
        next_snap["revision"] = rev_num
        next_snap["adaptation_opt_in"] = opt_in

        revision = PreferenceRevision(
            revision=rev_num,
            project_id=pid,
            action="set_adaptation_opt_in",
            timestamp_utc=_utc_now(),
            reason=clean_reason or f"adaptation_opt_in={opt_in}",
            value="true" if opt_in else "false",
        )
        state["next_revision"] = rev_num + 1
        state["undo_stack"].append(next_snap)
        state["revisions"].append(revision)
        self._save()
        return revision

    def pause_adaptation(
        self,
        project_id: str,
        paused: bool = True,
        *,
        reason: str = "",
    ) -> PreferenceRevision:
        """Pause (or unpause) adapted suggestions for ``project_id`` without losing history."""
        if type(paused) is not bool:
            raise PreferenceValidationError("invalid_flag", "paused must be a boolean")
        pid = _require_project_id(project_id)
        clean_reason = _require_reason(reason)

        state = self._ensure_project(pid)
        rev_num = int(state["next_revision"])
        next_snap = _clone_snapshot(state["undo_stack"][-1])
        next_snap["revision"] = rev_num
        next_snap["adaptation_paused"] = paused

        action = "pause_adaptation" if paused else "resume_adaptation"
        revision = PreferenceRevision(
            revision=rev_num,
            project_id=pid,
            action=action,
            timestamp_utc=_utc_now(),
            reason=clean_reason or f"adaptation_paused={paused}",
            value="true" if paused else "false",
        )
        state["next_revision"] = rev_num + 1
        state["undo_stack"].append(next_snap)
        state["revisions"].append(revision)
        self._save()
        return revision

    def resume_adaptation(self, project_id: str, *, reason: str = "") -> PreferenceRevision:
        """Resume adaptation for ``project_id``."""
        return self.pause_adaptation(project_id, False, reason=reason or "resume adaptation")

    def undo(self, project_id: str, *, reason: str = "undo last preference change") -> PreferenceRevision | None:
        """Revert ``project_id`` to the previous snapshot while preserving immutable history."""
        pid = _require_project_id(project_id)
        clean_reason = _require_reason(reason)
        state = self._projects.get(pid)
        if state is None or len(state["undo_stack"]) <= 1:
            return None

        state["undo_stack"].pop()
        restored = state["undo_stack"][-1]
        rev_num = int(state["next_revision"])
        revision = PreferenceRevision(
            revision=rev_num,
            project_id=pid,
            action="undo",
            timestamp_utc=_utc_now(),
            reason=clean_reason,
            restored_from_revision=int(restored["revision"]),
        )
        state["next_revision"] = rev_num + 1
        state["revisions"].append(revision)
        self._save()
        return revision

    def can_undo(self, project_id: str) -> bool:
        """True when `undo` would restore an earlier snapshot for ``project_id``."""
        state = self._projects.get(_require_project_id(project_id))
        return state is not None and len(state["undo_stack"]) > 1

    def reset_project(self, project_id: str, *, reason: str = "reset project preferences") -> PreferenceRevision:
        """Clear all preference layers and adaptation flags for ``project_id`` only."""
        pid = _require_project_id(project_id)
        clean_reason = _require_reason(reason)

        state = self._ensure_project(pid)
        rev_num = int(state["next_revision"])
        cleared_snap = _empty_project_snapshot()
        cleared_snap["revision"] = rev_num

        revision = PreferenceRevision(
            revision=rev_num,
            project_id=pid,
            action="reset_project",
            timestamp_utc=_utc_now(),
            reason=clean_reason,
        )
        state["next_revision"] = rev_num + 1
        state["undo_stack"].append(cleared_snap)
        state["revisions"].append(revision)
        self._save()
        return revision

    def history(self, project_id: str) -> tuple[PreferenceRevision, ...]:
        """Return the immutable revision log for ``project_id``."""
        pid = _require_project_id(project_id)
        state = self._projects.get(pid)
        if state is None:
            return ()
        return tuple(state["revisions"])

    def resolve(self, project_id: str, key: str) -> EffectivePreference:
        """Resolve the effective preference value and provenance for ``(project_id, key)``."""
        pid = _require_project_id(project_id)
        pref_key = validate_preference_key(key)
        snap = self._current_snapshot(pid)
        layers = snap["layers"]
        adaptation_allowed = bool(snap["adaptation_opt_in"]) and not bool(snap["adaptation_paused"])

        for layer in PRECEDENCE_ORDER:
            if layer is PreferenceLayer.ADAPTED_SUGGESTION and not adaptation_allowed:
                continue
            layer_entries = layers.get(layer.value)
            if layer_entries and pref_key in layer_entries:
                entry = layer_entries[pref_key]
                return EffectivePreference(
                    key=pref_key,
                    value=str(entry["value"]),
                    source_layer=layer,
                    revision=int(entry["revision"]),
                    reason=str(entry.get("reason", "")),
                )

        state = self._projects.get(pid)
        restoring = _RESTORING_ACTIONS
        for change in reversed(state["revisions"] if state is not None else ()):
            if change.action in restoring:
                # A project that was reset or undone keeps its history: the default it fell back to
                # carries the revision that restored it, never the never-touched revision 0.
                return EffectivePreference(
                    key=pref_key,
                    value=SYSTEM_DEFAULT_PREFERENCES[pref_key],
                    source_layer=restoring[change.action],
                    revision=change.revision,
                    reason=change.reason,
                )
        return EffectivePreference(
            key=pref_key,
            value=SYSTEM_DEFAULT_PREFERENCES[pref_key],
            source_layer=PreferenceLayer.SYSTEM_DEFAULT,
            revision=0,
            reason="system default",
        )

    def resolve_all(self, project_id: str) -> dict[str, EffectivePreference]:
        """Resolve all allowed interaction preferences for ``project_id``."""
        pid = _require_project_id(project_id)
        return {key: self.resolve(pid, key) for key in ALLOWED_PREFERENCE_DOMAINS}


# ---------------------------------------------------------------- SUB-303


def _validate_bounded_ref(value: Any, field: str) -> str:
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise UsefulnessPrivacyError(f"{field} must not contain raw binary media")
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise UsefulnessError("invalid_record", f"{field} must be a non-empty string")
    if "\n" in value or "\r" in value:
        raise UsefulnessPrivacyError(f"{field} must be a single-line reference, not a transcript")
    if _MEDIA_DATA_URI_RE.search(value):
        raise UsefulnessPrivacyError(f"{field} must not contain inline media data URIs")
    if len(value) > _MAX_REF_CHARS:
        raise UsefulnessPrivacyError(
            f"{field} exceeds bounded reference limit ({_MAX_REF_CHARS} chars); full transcripts are forbidden"
        )
    return value.strip()


def _require_bool(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise UsefulnessError("invalid_record", f"{field} must be a boolean")
    return value


def _require_nonneg_int(value: Any, field: str) -> int:
    if type(value) is not int or value < 0:
        raise UsefulnessError("invalid_record", f"{field} must be a non-negative integer")
    return value


def _require_nonneg_float(value: Any, field: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(float(value)) or float(value) < 0.0:
        raise UsefulnessError("invalid_record", f"{field} must be a finite non-negative number")
    return float(value)


def _check_mapping_for_forbidden_fields(raw: Mapping[str, Any]) -> None:
    for key, val in raw.items():
        key_norm = str(key).strip().lower()
        if key_norm in _FORBIDDEN_STUDY_FIELDS:
            raise UsefulnessPrivacyError(f"forbidden raw media/transcript field {key!r}")
        if isinstance(val, (bytes, bytearray, memoryview)):
            raise UsefulnessPrivacyError(f"field {key!r} contains forbidden raw binary data")
        if isinstance(val, str) and _MEDIA_DATA_URI_RE.search(val):
            raise UsefulnessPrivacyError(f"field {key!r} contains forbidden inline media data URI")
        if key_norm not in _RECORD_EXPECTED_FIELDS:
            raise UsefulnessPrivacyError(
                f"unexpected field {key!r}; only structured SessionOutcomeRecord metrics are allowed"
            )


@dataclass(frozen=True, slots=True)
class SessionOutcomeRecord:
    """Structured local usefulness outcome record (strictly free of raw media/transcripts)."""

    arm_id: str
    task_id: str
    goal_ref: str
    evidence_ref: str
    view_revision: str
    display_mode: str
    decision_correct: bool
    active_human_seconds: float
    interruption_count: int
    rework_count: int
    unresolved: bool
    user_corrected: bool
    tokens_used: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "arm_id", _validate_bounded_ref(self.arm_id, "arm_id"))
        object.__setattr__(self, "task_id", _validate_bounded_ref(self.task_id, "task_id"))
        object.__setattr__(self, "goal_ref", _validate_bounded_ref(self.goal_ref, "goal_ref"))
        object.__setattr__(self, "evidence_ref", _validate_bounded_ref(self.evidence_ref, "evidence_ref"))
        rev_str = str(self.view_revision) if type(self.view_revision) is int else self.view_revision
        object.__setattr__(self, "view_revision", _validate_bounded_ref(rev_str, "view_revision"))
        _, valid_mode = validate_preference_key_value("display_mode", self.display_mode)
        object.__setattr__(self, "display_mode", valid_mode)
        object.__setattr__(self, "decision_correct", _require_bool(self.decision_correct, "decision_correct"))
        object.__setattr__(
            self,
            "active_human_seconds",
            _require_nonneg_float(self.active_human_seconds, "active_human_seconds"),
        )
        object.__setattr__(self, "interruption_count", _require_nonneg_int(self.interruption_count, "interruption_count"))
        object.__setattr__(self, "rework_count", _require_nonneg_int(self.rework_count, "rework_count"))
        object.__setattr__(self, "unresolved", _require_bool(self.unresolved, "unresolved"))
        object.__setattr__(self, "user_corrected", _require_bool(self.user_corrected, "user_corrected"))
        object.__setattr__(self, "tokens_used", _require_nonneg_int(self.tokens_used, "tokens_used"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "task_id": self.task_id,
            "goal_ref": self.goal_ref,
            "evidence_ref": self.evidence_ref,
            "view_revision": self.view_revision,
            "display_mode": self.display_mode,
            "decision_correct": self.decision_correct,
            "active_human_seconds": self.active_human_seconds,
            "interruption_count": self.interruption_count,
            "rework_count": self.rework_count,
            "unresolved": self.unresolved,
            "user_corrected": self.user_corrected,
            "tokens_used": self.tokens_used,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SessionOutcomeRecord:
        if not isinstance(raw, Mapping):
            raise UsefulnessError("invalid_record", "outcome record must be a mapping")
        _check_mapping_for_forbidden_fields(raw)
        missing = sorted(_RECORD_EXPECTED_FIELDS - set(raw.keys()))
        if missing:
            raise UsefulnessError("missing_fields", f"missing required outcome fields: {', '.join(missing)}")
        return cls(
            arm_id=raw["arm_id"],
            task_id=raw["task_id"],
            goal_ref=raw["goal_ref"],
            evidence_ref=raw["evidence_ref"],
            view_revision=raw["view_revision"],
            display_mode=raw["display_mode"],
            decision_correct=raw["decision_correct"],
            active_human_seconds=raw["active_human_seconds"],
            interruption_count=raw["interruption_count"],
            rework_count=raw["rework_count"],
            unresolved=raw["unresolved"],
            user_corrected=raw["user_corrected"],
            tokens_used=raw["tokens_used"],
        )


@dataclass(frozen=True, slots=True)
class DisplaySuggestion:
    """Single reversible presentation suggestion derived from matched-task evaluation."""

    key: str
    from_value: str
    to_value: str
    reversible: bool
    target_layer: PreferenceLayer
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "from_value": self.from_value,
            "to_value": self.to_value,
            "reversible": self.reversible,
            "target_layer": self.target_layer.value,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class MatchedTaskDelta:
    """Paired baseline-vs-candidate metric delta on one shared ``task_id``."""

    task_id: str
    decision_delta: int
    active_human_seconds_delta: float
    interruption_delta: int
    rework_delta: int
    unresolved_delta: int
    user_corrected_delta: int
    tokens_delta: int
    improved: bool
    regressed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "decision_delta": self.decision_delta,
            "active_human_seconds_delta": self.active_human_seconds_delta,
            "interruption_delta": self.interruption_delta,
            "rework_delta": self.rework_delta,
            "unresolved_delta": self.unresolved_delta,
            "user_corrected_delta": self.user_corrected_delta,
            "tokens_delta": self.tokens_delta,
            "improved": self.improved,
            "regressed": self.regressed,
        }


@dataclass(frozen=True, slots=True)
class UsefulnessEvaluation:
    """Deterministic matched-arm evaluation result."""

    baseline_arm: str
    candidate_arm: str
    outcome: str  # "suggest_change" | "keep_baseline"
    matched_task_ids: tuple[str, ...]
    unmatched_baseline_tasks: tuple[str, ...]
    unmatched_candidate_tasks: tuple[str, ...]
    matched_task_count: int
    unmatched_task_count: int
    decision_accuracy_baseline: float
    decision_accuracy_candidate: float
    decision_quality_delta: float
    decision_regressions: int
    mean_active_human_seconds_baseline: float
    mean_active_human_seconds_candidate: float
    active_human_seconds_delta: float
    mean_interruptions_baseline: float
    mean_interruptions_candidate: float
    interruption_delta: float
    mean_rework_baseline: float
    mean_rework_candidate: float
    rework_delta: float
    unresolved_rate_baseline: float
    unresolved_rate_candidate: float
    unresolved_rate_delta: float
    unresolved_regressions: int
    user_correction_rate_baseline: float
    user_correction_rate_candidate: float
    user_correction_rate_delta: float
    mean_tokens_baseline: float
    mean_tokens_candidate: float
    tokens_delta: float
    suggestion: DisplaySuggestion | None
    uncertainty_reason: str | None
    per_task_deltas: tuple[MatchedTaskDelta, ...]
    voluntary_reporting_enabled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_arm": self.baseline_arm,
            "candidate_arm": self.candidate_arm,
            "outcome": self.outcome,
            "matched_task_ids": list(self.matched_task_ids),
            "unmatched_baseline_tasks": list(self.unmatched_baseline_tasks),
            "unmatched_candidate_tasks": list(self.unmatched_candidate_tasks),
            "matched_task_count": self.matched_task_count,
            "unmatched_task_count": self.unmatched_task_count,
            "decision_accuracy_baseline": self.decision_accuracy_baseline,
            "decision_accuracy_candidate": self.decision_accuracy_candidate,
            "decision_quality_delta": self.decision_quality_delta,
            "decision_regressions": self.decision_regressions,
            "mean_active_human_seconds_baseline": self.mean_active_human_seconds_baseline,
            "mean_active_human_seconds_candidate": self.mean_active_human_seconds_candidate,
            "active_human_seconds_delta": self.active_human_seconds_delta,
            "mean_interruptions_baseline": self.mean_interruptions_baseline,
            "mean_interruptions_candidate": self.mean_interruptions_candidate,
            "interruption_delta": self.interruption_delta,
            "mean_rework_baseline": self.mean_rework_baseline,
            "mean_rework_candidate": self.mean_rework_candidate,
            "rework_delta": self.rework_delta,
            "unresolved_rate_baseline": self.unresolved_rate_baseline,
            "unresolved_rate_candidate": self.unresolved_rate_candidate,
            "unresolved_rate_delta": self.unresolved_rate_delta,
            "unresolved_regressions": self.unresolved_regressions,
            "user_correction_rate_baseline": self.user_correction_rate_baseline,
            "user_correction_rate_candidate": self.user_correction_rate_candidate,
            "user_correction_rate_delta": self.user_correction_rate_delta,
            "mean_tokens_baseline": self.mean_tokens_baseline,
            "mean_tokens_candidate": self.mean_tokens_candidate,
            "tokens_delta": self.tokens_delta,
            "suggestion": None if self.suggestion is None else self.suggestion.to_dict(),
            "uncertainty_reason": self.uncertainty_reason,
            "per_task_deltas": [delta.to_dict() for delta in self.per_task_deltas],
            "voluntary_reporting_enabled": self.voluntary_reporting_enabled,
        }


def evaluate_matched_arms(
    records: Sequence[SessionOutcomeRecord],
    baseline_arm: str,
    candidate_arm: str,
    *,
    min_matched_tasks: int = 3,
    voluntary_reporting_enabled: bool = False,
) -> UsefulnessEvaluation:
    """Compare ``baseline_arm`` vs ``candidate_arm`` strictly on shared ``task_id`` pairs.

    Unmatched tasks are flagged in the returned ``UsefulnessEvaluation`` and excluded
    from all paired metric deltas. Emits at most one reversible ``display_mode``
    suggestion only when supported consistently across matched tasks without regressing
    decision quality or increasing the unresolved rate; otherwise returns
    ``keep_baseline`` with an explicit ``uncertainty_reason``.
    """
    if type(min_matched_tasks) is not int or min_matched_tasks < 1:
        raise UsefulnessError("invalid_min_matched_tasks", "min_matched_tasks must be a positive integer")
    base_id = _validate_bounded_ref(baseline_arm, "baseline_arm")
    cand_id = _validate_bounded_ref(candidate_arm, "candidate_arm")

    baseline_by_task: dict[str, SessionOutcomeRecord] = {}
    candidate_by_task: dict[str, SessionOutcomeRecord] = {}
    for rec in records:
        if rec.arm_id == base_id:
            if rec.task_id in baseline_by_task:
                raise UsefulnessError(
                    "duplicate_arm_task",
                    f"duplicate outcome for arm {base_id!r}, task {rec.task_id!r}",
                )
            baseline_by_task[rec.task_id] = rec
        elif rec.arm_id == cand_id:
            if rec.task_id in candidate_by_task:
                raise UsefulnessError(
                    "duplicate_arm_task",
                    f"duplicate outcome for arm {cand_id!r}, task {rec.task_id!r}",
                )
            candidate_by_task[rec.task_id] = rec

    shared_ids = tuple(sorted(set(baseline_by_task) & set(candidate_by_task)))
    unmatched_base = tuple(sorted(set(baseline_by_task) - set(candidate_by_task)))
    unmatched_cand = tuple(sorted(set(candidate_by_task) - set(baseline_by_task)))
    unmatched_count = len(unmatched_base) + len(unmatched_cand)

    if not shared_ids:
        return UsefulnessEvaluation(
            baseline_arm=base_id,
            candidate_arm=cand_id,
            outcome="keep_baseline",
            matched_task_ids=(),
            unmatched_baseline_tasks=unmatched_base,
            unmatched_candidate_tasks=unmatched_cand,
            matched_task_count=0,
            unmatched_task_count=unmatched_count,
            decision_accuracy_baseline=0.0,
            decision_accuracy_candidate=0.0,
            decision_quality_delta=0.0,
            decision_regressions=0,
            mean_active_human_seconds_baseline=0.0,
            mean_active_human_seconds_candidate=0.0,
            active_human_seconds_delta=0.0,
            mean_interruptions_baseline=0.0,
            mean_interruptions_candidate=0.0,
            interruption_delta=0.0,
            mean_rework_baseline=0.0,
            mean_rework_candidate=0.0,
            rework_delta=0.0,
            unresolved_rate_baseline=0.0,
            unresolved_rate_candidate=0.0,
            unresolved_rate_delta=0.0,
            unresolved_regressions=0,
            user_correction_rate_baseline=0.0,
            user_correction_rate_candidate=0.0,
            user_correction_rate_delta=0.0,
            mean_tokens_baseline=0.0,
            mean_tokens_candidate=0.0,
            tokens_delta=0.0,
            suggestion=None,
            uncertainty_reason="no_matched_tasks",
            per_task_deltas=(),
            voluntary_reporting_enabled=voluntary_reporting_enabled,
        )

    n = len(shared_ids)
    per_task: list[MatchedTaskDelta] = []
    base_modes: set[str] = set()
    cand_modes: set[str] = set()
    decision_regressions = 0
    unresolved_regressions = 0

    for tid in shared_ids:
        b = baseline_by_task[tid]
        c = candidate_by_task[tid]
        base_modes.add(b.display_mode)
        cand_modes.add(c.display_mode)

        d_delta = int(c.decision_correct) - int(b.decision_correct)
        t_delta = c.active_human_seconds - b.active_human_seconds
        i_delta = c.interruption_count - b.interruption_count
        r_delta = c.rework_count - b.rework_count
        u_delta = int(c.unresolved) - int(b.unresolved)
        corr_delta = int(c.user_corrected) - int(b.user_corrected)
        tok_delta = c.tokens_used - b.tokens_used

        if d_delta < 0:
            decision_regressions += 1
        if u_delta > 0:
            unresolved_regressions += 1

        task_regressed = d_delta < 0 or u_delta > 0 or i_delta > 0 or r_delta > 0 or t_delta > _EPSILON
        task_improved = (
            d_delta >= 0
            and u_delta <= 0
            and i_delta <= 0
            and r_delta <= 0
            and (d_delta > 0 or u_delta < 0 or i_delta < 0 or r_delta < 0 or t_delta < -_EPSILON)
        )
        per_task.append(
            MatchedTaskDelta(
                task_id=tid,
                decision_delta=d_delta,
                active_human_seconds_delta=t_delta,
                interruption_delta=i_delta,
                rework_delta=r_delta,
                unresolved_delta=u_delta,
                user_corrected_delta=corr_delta,
                tokens_delta=tok_delta,
                improved=task_improved,
                regressed=task_regressed,
            )
        )

    base_matched = [baseline_by_task[tid] for tid in shared_ids]
    cand_matched = [candidate_by_task[tid] for tid in shared_ids]

    acc_base = sum(int(r.decision_correct) for r in base_matched) / n
    acc_cand = sum(int(r.decision_correct) for r in cand_matched) / n
    acc_delta = acc_cand - acc_base

    sec_base = sum(r.active_human_seconds for r in base_matched) / n
    sec_cand = sum(r.active_human_seconds for r in cand_matched) / n
    sec_delta = sec_cand - sec_base

    int_base = sum(r.interruption_count for r in base_matched) / n
    int_cand = sum(r.interruption_count for r in cand_matched) / n
    int_delta = int_cand - int_base

    rew_base = sum(r.rework_count for r in base_matched) / n
    rew_cand = sum(r.rework_count for r in cand_matched) / n
    rew_delta = rew_cand - rew_base

    unres_base = sum(int(r.unresolved) for r in base_matched) / n
    unres_cand = sum(int(r.unresolved) for r in cand_matched) / n
    unres_delta = unres_cand - unres_base

    corr_base = sum(int(r.user_corrected) for r in base_matched) / n
    corr_cand = sum(int(r.user_corrected) for r in cand_matched) / n
    corr_delta = corr_cand - corr_base

    tok_base = sum(r.tokens_used for r in base_matched) / n
    tok_cand = sum(r.tokens_used for r in cand_matched) / n
    tok_delta = tok_cand - tok_base

    suggestion: DisplaySuggestion | None = None
    uncertainty_reason: str | None = None
    outcome = "keep_baseline"

    improved_tasks = sum(1 for item in per_task if item.improved)
    regressed_tasks = sum(1 for item in per_task if item.regressed)
    majority_threshold = math.ceil(0.6 * n)

    if n < min_matched_tasks:
        uncertainty_reason = (
            f"insufficient_matched_tasks: matched {n} tasks, require at least {min_matched_tasks}"
        )
    elif decision_regressions > 0 or acc_delta < -_EPSILON:
        uncertainty_reason = (
            f"decision_quality_regressed: delta={acc_delta:.4f}, regressions={decision_regressions}"
        )
    elif unresolved_regressions > 0 or unres_delta > _EPSILON:
        uncertainty_reason = (
            f"unresolved_rate_increased: delta={unres_delta:.4f}, regressions={unresolved_regressions}"
        )
    elif int_delta > _EPSILON or rew_delta > _EPSILON:
        uncertainty_reason = (
            f"interaction_friction_regressed: interruption_delta={int_delta:.4f}, rework_delta={rew_delta:.4f}"
        )
    elif len(base_modes) != 1 or len(cand_modes) != 1 or base_modes == cand_modes:
        uncertainty_reason = (
            f"ambiguous_or_identical_display_mode: baseline={sorted(base_modes)}, candidate={sorted(cand_modes)}"
        )
    else:
        meaningful_gain = (
            acc_delta > _EPSILON
            or unres_delta < -_EPSILON
            or int_delta < -_EPSILON
            or rew_delta < -_EPSILON
            or sec_delta < -max(1.0, 0.05 * sec_base)
        )
        if not meaningful_gain:
            uncertainty_reason = "no_clear_improvement: matched deltas do not show a meaningful usefulness gain"
        elif improved_tasks < majority_threshold or improved_tasks <= regressed_tasks:
            uncertainty_reason = (
                f"inconsistent_across_matched_tasks: improved={improved_tasks}/{n}, regressed={regressed_tasks}/{n}"
            )
        else:
            from_mode = next(iter(base_modes))
            to_mode = next(iter(cand_modes))
            outcome = "suggest_change"
            suggestion = DisplaySuggestion(
                key="display_mode",
                from_value=from_mode,
                to_value=to_mode,
                reversible=True,
                target_layer=PreferenceLayer.ADAPTED_SUGGESTION,
                reason=(
                    f"matched {n} tasks: display_mode {from_mode!r} -> {to_mode!r} "
                    f"(decision_delta={acc_delta:+.3f}, human_sec_delta={sec_delta:+.2f}s, "
                    f"interruption_delta={int_delta:+.2f}, rework_delta={rew_delta:+.2f}, "
                    f"unresolved_delta={unres_delta:+.3f})"
                ),
            )

    return UsefulnessEvaluation(
        baseline_arm=base_id,
        candidate_arm=cand_id,
        outcome=outcome,
        matched_task_ids=shared_ids,
        unmatched_baseline_tasks=unmatched_base,
        unmatched_candidate_tasks=unmatched_cand,
        matched_task_count=n,
        unmatched_task_count=unmatched_count,
        decision_accuracy_baseline=acc_base,
        decision_accuracy_candidate=acc_cand,
        decision_quality_delta=acc_delta,
        decision_regressions=decision_regressions,
        mean_active_human_seconds_baseline=sec_base,
        mean_active_human_seconds_candidate=sec_cand,
        active_human_seconds_delta=sec_delta,
        mean_interruptions_baseline=int_base,
        mean_interruptions_candidate=int_cand,
        interruption_delta=int_delta,
        mean_rework_baseline=rew_base,
        mean_rework_candidate=rew_cand,
        rework_delta=rew_delta,
        unresolved_rate_baseline=unres_base,
        unresolved_rate_candidate=unres_cand,
        unresolved_rate_delta=unres_delta,
        unresolved_regressions=unresolved_regressions,
        user_correction_rate_baseline=corr_base,
        user_correction_rate_candidate=corr_cand,
        user_correction_rate_delta=corr_delta,
        mean_tokens_baseline=tok_base,
        mean_tokens_candidate=tok_cand,
        tokens_delta=tok_delta,
        suggestion=suggestion,
        uncertainty_reason=uncertainty_reason,
        per_task_deltas=tuple(per_task),
        voluntary_reporting_enabled=voluntary_reporting_enabled,
    )


class UsefulnessStudyStore:
    """Strictly local, offline-only ``0o600`` store for matched usefulness evaluations."""

    def __init__(
        self,
        path: Path | str,
        *,
        opt_in: bool | None = None,
        voluntary_reporting: bool = False,
    ) -> None:
        if opt_in is not None and type(opt_in) is not bool:
            raise UsefulnessError("invalid_flag", "opt_in must be a boolean or None")
        if type(voluntary_reporting) is not bool:
            raise UsefulnessError("invalid_flag", "voluntary_reporting must be a boolean")
        self._path = Path(path)
        self._opt_in: bool = False
        self._voluntary_reporting: bool = False
        self._records: list[SessionOutcomeRecord] = []
        self._load()
        changed = False
        if opt_in is not None and opt_in != self._opt_in:
            self._opt_in = opt_in
            changed = True
        if voluntary_reporting != self._voluntary_reporting:
            self._voluntary_reporting = voluntary_reporting
            changed = True
        if changed:
            self._save()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def opt_in(self) -> bool:
        return self._opt_in

    @property
    def voluntary_reporting(self) -> bool:
        """Whether voluntary reporting is enabled (always offline; zero network transport)."""
        return self._voluntary_reporting

    def _load(self) -> None:
        raw = _read_regular_json(self._path)
        if raw is None:
            return
        if raw.get("schema") != USEFULNESS_STORE_SCHEMA:
            raise PreferenceStorageError(
                "store_schema_mismatch",
                f"expected schema {USEFULNESS_STORE_SCHEMA!r}, got {raw.get('schema')!r}",
            )
        self._opt_in = bool(raw.get("opt_in", False))
        self._voluntary_reporting = bool(raw.get("voluntary_reporting", False))
        raw_records = raw.get("records", [])
        if not isinstance(raw_records, list):
            raise PreferenceStorageError("store_corrupt", "records must be a JSON array")
        self._records = [SessionOutcomeRecord.from_dict(item) for item in raw_records]

    def _save(self) -> None:
        payload = {
            "schema": USEFULNESS_STORE_SCHEMA,
            "opt_in": self._opt_in,
            "voluntary_reporting": self._voluntary_reporting,
            "records": [record.to_dict() for record in self._records],
        }
        _atomic_write_json_0600(self._path, payload)

    def set_opt_in(self, enabled: bool) -> None:
        """Enable or disable local usefulness outcome recording."""
        if type(enabled) is not bool:
            raise UsefulnessError("invalid_flag", "enabled must be a boolean")
        self._opt_in = enabled
        self._save()

    def record_outcome(self, record: SessionOutcomeRecord | Mapping[str, Any]) -> SessionOutcomeRecord:
        """Persist one structured ``SessionOutcomeRecord`` locally (requires ``opt_in=True``)."""
        if not self._opt_in:
            raise StudyOptInRequiredError()
        parsed = record if isinstance(record, SessionOutcomeRecord) else SessionOutcomeRecord.from_dict(record)
        for existing in self._records:
            if existing.arm_id == parsed.arm_id and existing.task_id == parsed.task_id:
                raise UsefulnessError(
                    "duplicate_arm_task",
                    f"outcome already recorded for arm {parsed.arm_id!r}, task {parsed.task_id!r}",
                )
        self._records.append(parsed)
        self._save()
        return parsed

    def records(self, arm_id: str | None = None) -> tuple[SessionOutcomeRecord, ...]:
        """Return recorded outcomes, optionally filtered by ``arm_id``."""
        if arm_id is None:
            return tuple(self._records)
        return tuple(rec for rec in self._records if rec.arm_id == arm_id)

    def evaluate_matched_arms(
        self,
        baseline_arm: str,
        candidate_arm: str,
        *,
        min_matched_tasks: int = 3,
    ) -> UsefulnessEvaluation:
        """Run matched-arm evaluation locally over stored records."""
        return evaluate_matched_arms(
            self._records,
            baseline_arm,
            candidate_arm,
            min_matched_tasks=min_matched_tasks,
            voluntary_reporting_enabled=self._voluntary_reporting,
        )

    def clear(self) -> None:
        """Remove all stored local outcome records."""
        self._records.clear()
        self._save()


def apply_display_suggestion(
    store: PreferenceStore,
    project_id: str,
    evaluation: UsefulnessEvaluation,
) -> PreferenceRevision | None:
    """Apply a ``UsefulnessEvaluation`` suggestion reversibly to ``adapted_suggestion``."""
    if evaluation.outcome != "suggest_change" or evaluation.suggestion is None:
        return None
    suggestion = evaluation.suggestion
    return store.set_preference(
        project_id,
        suggestion.key,
        suggestion.to_value,
        layer=suggestion.target_layer,
        reason=suggestion.reason,
    )
