"""Named local Rex workspace recipes: atomic persistence, preview, idempotent replay, and owned-only rollback.

Composes ``rex_layers``, ``rex_client_ops``, ``rex_glyph_floating``, and ``rex_protocol`` to
save, edit, preview, idempotently apply/resume, and cleanly disable local Rex workspaces
across Manager, TUI, and Mac app surfaces without stealing focus or touching unowned blocks.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import math
import os
import re
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Final
from uuid import uuid4

from .limits import LIMITS
from .rex_client_ops import (
    TERMINAL_BLOCK_CREATOR,
    RexClientError,
    call_rex_api,
    close_block_undoable,
    disown_blocks,
    make_rex_idempotency_key,
    request_block_ownership,
    reverse_focus_history,
)
from .rex_client_ops import (
    RexApiCaller as RexClientApiCaller,
)
from .rex_glyph_floating import (
    DEFAULT_GLYPH_PANEL_BOUNDS,
    ComparisonCard,
    EvidenceIdentity,
    QuestionCard,
    compute_content_sha256,
    render_comparison_card_text,
    render_question_card_text,
)
from .rex_layers import (
    FLOATING_LAYERS_API_REVISION,
    BlockInfo,
    Bounds,
    LayerState,
    RexLayerClient,
    RexLayerError,
    RexTargetAmbiguousError,
    RexTargetNotFoundError,
    SplitDirection,
    SplitSide,
    TargetKind,
    build_terminal_block_layout,
    compute_layer_idempotency_key,
    validate_block_label,
)
from .rex_protocol import RexProtocolRefused, validate_unix_endpoint

__all__ = [
    "DEFAULT_EXPECTED_CREATOR",
    "OWNED_PLACEMENT_RECEIPT_SCHEMA",
    "REGISTERED_SELECTION_SURFACES",
    "WORKSPACE_RECIPE_SCHEMA",
    "WORKSPACE_RECIPE_STORE_SCHEMA",
    "WORKSPACE_SELECTION_VIEW_SCHEMA",
    "AppliedPanelOutcome",
    "BlockIdentityMismatchError",
    "CreatorMismatchError",
    "DisableRestoreResult",
    "DisplayGeometry",
    "LegacyFloatingFallback",
    "OwnedPanelEntry",
    "OwnedPlacementReceipt",
    "OwnedPlacementReceiptStore",
    "PanelActionKind",
    "PanelPlacement",
    "PlannedPanelAction",
    "ProjectMismatchError",
    "RecipeApplyResult",
    "RecipeNotFoundError",
    "RecipePanelSpec",
    "RecipePreview",
    "RecoveryKind",
    "RecoveryOutcome",
    "RemoteRecipeRefusedError",
    "RollbackMode",
    "RollbackResult",
    "SelectionPanelProjection",
    "ServerIdentity",
    "ServerMismatchError",
    "WorkspaceRecipe",
    "WorkspaceRecipeError",
    "WorkspaceRecipeRunner",
    "WorkspaceRecipeStorageError",
    "WorkspaceRecipeStore",
    "WorkspaceRecipeValidationError",
    "WorkspaceSelectionView",
    "export_selection_view",
]

WORKSPACE_RECIPE_SCHEMA: Final[str] = "synth.rex-workspace-recipe.v1"
WORKSPACE_RECIPE_STORE_SCHEMA: Final[str] = "synth.rex-workspace-recipe-store.v1"
OWNED_PLACEMENT_RECEIPT_SCHEMA: Final[str] = "synth.rex-workspace-owned-receipt.v1"
WORKSPACE_SELECTION_VIEW_SCHEMA: Final[str] = "synth.rex-workspace-selection-view.v1"

REGISTERED_SELECTION_SURFACES: Final[tuple[str, ...]] = ("manager", "tui", "mac_app")
DEFAULT_EXPECTED_CREATOR: Final[str] = TERMINAL_BLOCK_CREATOR

_MAX_STORE_BYTES: Final[int] = LIMITS.rex_recipe_store_bytes
_MAX_ID_CHARS: Final[int] = LIMITS.plugin_host_identity_chars_max
_MAX_NAME_CHARS: Final[int] = LIMITS.rex_pick_choice_chars_max
_MAX_SHORTCUT_CHARS: Final[int] = LIMITS.rex_recipe_shortcut_chars
_DEFAULT_TIMEOUT_SECONDS: Final[float] = float(LIMITS.rex_view_cli_timeout_seconds)
_BOUNDS_EPSILON: Final[float] = 1e-6
_MIN_CLAMPED_DIM: Final[float] = LIMITS.rex_min_panel_fraction

_LOCAL_TRANSPORTS: Final[frozenset[str]] = frozenset({"unix", "named_pipe", "local"})
_REMOTE_SCHEME_RE = re.compile(r"^(?:ssh|tcp|tailnet|https?|wss?)://", re.IGNORECASE)
_CREATOR_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?)+$"
)
_EPHEMERAL_POSITION_ID_RE = re.compile(
    r"^(?:\d+|row[:#_-]?\d+|\(\s*\d+\s*,\s*\d+\s*\)|\d+\s*,\s*\d+|x=\d+[,;]y=\d+)$",
    re.IGNORECASE,
)


class PanelPlacement(StrEnum):
    """Supported placement targets for a workspace recipe panel."""

    FLOATING = "floating"
    SPLIT = "split"
    TAB = "tab"


class LegacyFloatingFallback(StrEnum):
    """Fallback strategy for floating panels when Rex API revision < 37."""

    TILED = "tiled"
    TEXT = "text"


class PanelActionKind(StrEnum):
    """Planned or executed lifecycle action for one panel in a workspace recipe."""

    CREATE = "create"
    RESUME_DETACHED = "resume_detached"
    REUSE = "reuse"
    RESIZE = "resize"
    RESTORE_MINIMIZED = "restore_minimized"
    FLOAT_EXISTING = "float_existing"
    FALLBACK_TILED = "fallback_tiled"
    FALLBACK_TEXT = "fallback_text"
    SKIP_DISABLED = "skip_disabled"
    SKIP_DELETED_SOURCE = "skip_deleted_source"


class RecoveryKind(StrEnum):
    """Typed recovery outcomes observed during preview, replay, or rollback."""

    DELETED_SOURCE = "deleted_source"
    DELETED_BLOCK = "deleted_block"
    REPLACED_CLIENT = "replaced_client"
    OWNED_BY_OTHER_CLIENT = "owned_by_other_client"
    DISPLAY_CHANGED = "display_changed"
    CAPABILITY_FALLBACK = "capability_fallback"


class RollbackMode(StrEnum):
    """How owned recipe panels are removed during rollback or disable."""

    CLOSE = "close"
    DETACH = "detach"


# ---------------------------------------------------------------------------
# Typed Error Hierarchy
# ---------------------------------------------------------------------------


class WorkspaceRecipeError(RuntimeError):
    """Base typed error for local Rex workspace recipe operations."""

    def __init__(self, code: str, stage: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.stage = stage
        self.detail = detail

    def payload(self) -> dict[str, Any]:
        return {
            "service": "rex_workspace_recipes",
            "stage": self.stage,
            "code": self.code,
            "detail": self.detail,
        }


class WorkspaceRecipeValidationError(WorkspaceRecipeError, ValueError):
    """Raised when recipe fields, panel specs, bounds, or identifiers are invalid."""


class WorkspaceRecipeStorageError(WorkspaceRecipeError):
    """Raised when atomic 0o600 recipe or receipt storage encounters corruption or symlinks."""


class RecipeNotFoundError(WorkspaceRecipeError):
    """Raised when a named workspace recipe does not exist in the store."""

    def __init__(self, identifier: str) -> None:
        self.identifier = identifier
        super().__init__(
            "recipe_not_found",
            "store",
            f"Workspace recipe {identifier!r} was not found.",
        )


class RemoteRecipeRefusedError(WorkspaceRecipeError):
    """Raised when attempting to preview, apply, or rollback a recipe against a remote Rex server."""

    def __init__(self, detail: str, *, server: str | None = None, stage: str = "remote_guard") -> None:
        self.server = server
        super().__init__("remote_recipe_refused", stage, detail)

    def payload(self) -> dict[str, Any]:
        body = super().payload()
        if self.server is not None:
            body["server"] = self.server
        return body


class ServerMismatchError(WorkspaceRecipeError):
    """Raised when the connected Rex server ID does not match ``recipe.expected_server_id``."""

    def __init__(self, expected_server_id: str, actual_server_id: str) -> None:
        self.expected_server_id = expected_server_id
        self.actual_server_id = actual_server_id
        super().__init__(
            "server_mismatch",
            "verify_server",
            f"Connected Rex server {actual_server_id!r} does not match recipe expected_server_id "
            f"{expected_server_id!r}.",
        )

    def payload(self) -> dict[str, Any]:
        body = super().payload()
        body["expected_server_id"] = self.expected_server_id
        body["actual_server_id"] = self.actual_server_id
        return body


class ProjectMismatchError(WorkspaceRecipeError):
    """Raised when the active ``project_id`` does not match ``recipe.project_id``."""

    def __init__(self, expected_project_id: str, actual_project_id: str) -> None:
        self.expected_project_id = expected_project_id
        self.actual_project_id = actual_project_id
        super().__init__(
            "project_mismatch",
            "verify_project",
            f"Active project_id {actual_project_id!r} does not match recipe project_id "
            f"{expected_project_id!r}.",
        )

    def payload(self) -> dict[str, Any]:
        body = super().payload()
        body["expected_project_id"] = self.expected_project_id
        body["actual_project_id"] = self.actual_project_id
        return body


class CreatorMismatchError(WorkspaceRecipeError):
    """Raised when a live block's ``creator_name`` differs from the panel's ``expected_creator``."""

    def __init__(
        self,
        *,
        block_id: str,
        expected_creator: str,
        actual_creator: str | None,
    ) -> None:
        self.block_id = block_id
        self.expected_creator = expected_creator
        self.actual_creator = actual_creator
        super().__init__(
            "creator_mismatch",
            "verify_creator",
            f"Block {block_id!r} has creator {actual_creator!r}, expected {expected_creator!r}.",
        )

    def payload(self) -> dict[str, Any]:
        body = super().payload()
        body["block_id"] = self.block_id
        body["expected_creator"] = self.expected_creator
        body["actual_creator"] = self.actual_creator
        return body


class BlockIdentityMismatchError(WorkspaceRecipeError):
    """Raised when a resolved block ID does not match the caller-expected block identity."""

    def __init__(self, *, expected_block_id: str, actual_block_id: str, panel_id: str) -> None:
        self.expected_block_id = expected_block_id
        self.actual_block_id = actual_block_id
        self.panel_id = panel_id
        super().__init__(
            "block_identity_mismatch",
            "verify_block",
            f"Panel {panel_id!r} resolved to {actual_block_id!r}, expected {expected_block_id!r}.",
        )

    def payload(self) -> dict[str, Any]:
        body = super().payload()
        body["panel_id"] = self.panel_id
        body["expected_block_id"] = self.expected_block_id
        body["actual_block_id"] = self.actual_block_id
        return body


# ---------------------------------------------------------------------------
# Validation & Atomic 0o600 Storage Helpers
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in value)


def _validate_semantic_id(
    value: object,
    field_name: str,
    *,
    allow_whitespace: bool = False,
    reject_ephemeral_position: bool = True,
    max_chars: int = _MAX_ID_CHARS,
) -> str:
    if type(value) is not str:
        raise WorkspaceRecipeValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} must be a non-empty string (got {type(value).__name__}).",
        )
    cleaned = value.strip() if allow_whitespace else value
    if not cleaned or _has_control_chars(cleaned):
        raise WorkspaceRecipeValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} must be non-empty without control characters.",
        )
    if not allow_whitespace and any(ch.isspace() for ch in cleaned):
        raise WorkspaceRecipeValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} must not contain whitespace.",
        )
    if len(cleaned) > max_chars:
        raise WorkspaceRecipeValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} exceeds {max_chars} characters.",
        )
    if reject_ephemeral_position and _EPHEMERAL_POSITION_ID_RE.fullmatch(cleaned):
        raise WorkspaceRecipeValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} must be a stable semantic identifier, not a row number or coordinate.",
        )
    return cleaned


def _validate_creator(value: object) -> str:
    if type(value) is not str or not _CREATOR_RE.fullmatch(value):
        raise WorkspaceRecipeValidationError(
            "invalid_expected_creator",
            "validation",
            f"expected_creator must be a reverse-DNS creator name (got {value!r}).",
        )
    return value


def _validate_command(command: object) -> tuple[str, ...]:
    if isinstance(command, (str, bytes)) or not isinstance(command, Sequence) or not command:
        raise WorkspaceRecipeValidationError(
            "invalid_command",
            "validation",
            "Panel command must be a non-empty sequence of argv strings.",
        )
    argv: list[str] = []
    for idx, token in enumerate(command):
        if type(token) is not str or "\x00" in token:
            raise WorkspaceRecipeValidationError(
                "invalid_command",
                "validation",
                f"command[{idx}] must be a string without NUL bytes.",
            )
        argv.append(token)
    if not argv[0]:
        raise WorkspaceRecipeValidationError(
            "invalid_command",
            "validation",
            "command[0] must be a non-empty executable name or path.",
        )
    return tuple(argv)


def _normalize_env(
    env: Mapping[str, Any] | Sequence[tuple[str, Any]] | None,
) -> tuple[tuple[str, str | int | float | bool | None], ...]:
    if env is None:
        return ()
    items = list(env.items()) if isinstance(env, Mapping) else list(env)
    cleaned: list[tuple[str, str | int | float | bool | None]] = []
    seen: set[str] = set()
    for pair in items:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise WorkspaceRecipeValidationError(
                "invalid_env", "validation", "env entries must be (key, value) pairs."
            )
        key, val = pair
        if type(key) is not str or not key or "=" in key or _has_control_chars(key):
            raise WorkspaceRecipeValidationError(
                "invalid_env", "validation", f"Invalid environment variable name: {key!r}."
            )
        if key in seen:
            raise WorkspaceRecipeValidationError(
                "invalid_env", "validation", f"Duplicate environment variable: {key!r}."
            )
        if val is not None and not isinstance(val, (str, int, float, bool)):
            raise WorkspaceRecipeValidationError(
                "invalid_env",
                "validation",
                f"Unsupported environment value type for {key!r}: {type(val).__name__}.",
            )
        if isinstance(val, bool) and val is True:
            raise WorkspaceRecipeValidationError(
                "invalid_env",
                "validation",
                f"Rex terminal env accepts string, number, null, or false (got True for {key!r}).",
            )
        seen.add(key)
        cleaned.append((key, val))
    return tuple(sorted(cleaned, key=lambda item: item[0]))


def _reject_json_constant(token: str) -> Any:
    raise WorkspaceRecipeStorageError("store_corrupt", "storage", f"Disallowed JSON constant {token!r}.")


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
        raise WorkspaceRecipeStorageError(
            "store_unreadable", "storage", f"Unable to inspect directory {directory}: {error}"
        ) from error
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise WorkspaceRecipeStorageError(
            "store_path_invalid", "storage", "Storage parent must be a real directory, not a symlink."
        )
    return directory


def _read_regular_json(path: Path) -> dict[str, Any] | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise WorkspaceRecipeStorageError(
                "store_symlink_refused", "storage", "Store path must not be a symlink."
            ) from error
        raise WorkspaceRecipeStorageError(
            "store_unreadable", "storage", f"Unable to open store file: {error}"
        ) from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise WorkspaceRecipeStorageError(
                "store_not_regular", "storage", "Store path must be a regular file."
            )
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(_MAX_STORE_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _MAX_STORE_BYTES:
        raise WorkspaceRecipeStorageError(
            "store_corrupt", "storage", "Store file exceeds maximum allowed byte size."
        )
    try:
        parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise WorkspaceRecipeStorageError(
            "store_corrupt", "storage", f"Invalid JSON in store file: {error}"
        ) from error
    if not isinstance(parsed, dict):
        raise WorkspaceRecipeStorageError(
            "store_corrupt", "storage", "Store root must be a JSON object."
        )
    return parsed


def _atomic_write_json_0600(path: Path, payload: Mapping[str, Any]) -> None:
    parent = _validate_parent_dir(path.parent, create=True)
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        existing = None
    except OSError as error:
        raise WorkspaceRecipeStorageError(
            "store_unreadable", "storage", f"Unable to inspect store path: {error}"
        ) from error
    if existing is not None:
        if stat.S_ISLNK(existing.st_mode):
            raise WorkspaceRecipeStorageError(
                "store_symlink_refused", "storage", "Store path must not be a symlink."
            )
        if not stat.S_ISREG(existing.st_mode):
            raise WorkspaceRecipeStorageError(
                "store_not_regular", "storage", "Store path must be a regular file."
            )

    encoded = (json.dumps(payload, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
    tmp_path = parent / f".{path.name}.{uuid4().hex}.tmp"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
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


def _validate_local_server_endpoint(server: str | None, *, stage: str = "remote_guard") -> str | None:
    if server is None:
        return None
    if type(server) is not str or not server.strip():
        raise WorkspaceRecipeValidationError(
            "invalid_server", stage, "server endpoint must be a non-empty unix:// URI or None."
        )
    if _REMOTE_SCHEME_RE.match(server):
        raise RemoteRecipeRefusedError(
            f"Local workspace recipes refuse remote Rex server endpoint {server!r}; "
            "remote workspace replay is deferred to v0.0.7 (SUB-450).",
            server=server,
            stage=stage,
        )
    if not server.startswith("unix://"):
        raise RemoteRecipeRefusedError(
            f"Local workspace recipes require a local unix:// Rex socket endpoint (got {server!r}); "
            "remote targets are deferred to v0.0.7 (SUB-450).",
            server=server,
            stage=stage,
        )
    try:
        return validate_unix_endpoint(server)
    except RexProtocolRefused as exc:
        raise WorkspaceRecipeValidationError(exc.code, stage, str(exc)) from exc


# ---------------------------------------------------------------------------
# Display Geometry & Recipe / Selection / Receipt Models
# ---------------------------------------------------------------------------


_FULL_SAFE_AREA: Final[Bounds] = Bounds(0.0, 0.0, 1.0, 1.0)


@dataclass(frozen=True, slots=True)
class DisplayGeometry:
    """Viewport/display geometry used to detect display changes and clamp floating bounds."""

    width: int
    height: int
    display_id: str = "primary"
    safe_area: Bounds = _FULL_SAFE_AREA

    def __post_init__(self) -> None:
        if type(self.width) is not int or self.width <= 0:
            raise WorkspaceRecipeValidationError(
                "invalid_display", "display", "Display width must be a positive integer."
            )
        if type(self.height) is not int or self.height <= 0:
            raise WorkspaceRecipeValidationError(
                "invalid_display", "display", "Display height must be a positive integer."
            )
        clean_id = _validate_semantic_id(
            self.display_id, "display_id", reject_ephemeral_position=False
        )
        safe = Bounds.from_any(self.safe_area)
        object.__setattr__(self, "display_id", clean_id)
        object.__setattr__(self, "safe_area", safe)

    def fingerprint(self) -> str:
        payload = {
            "display_id": self.display_id,
            "width": self.width,
            "height": self.height,
            "safe_area": self.safe_area.to_list(),
        }
        return compute_content_sha256(payload)[:16]

    def fit_bounds(self, bounds: Bounds) -> Bounds:
        """Clamp ``bounds`` cleanly into ``safe_area`` within ``[0.0, 1.0]``."""
        valid = Bounds.from_any(bounds)
        safe = self.safe_area
        min_w = min(_MIN_CLAMPED_DIM, safe.w)
        min_h = min(_MIN_CLAMPED_DIM, safe.h)
        w = max(min_w, min(valid.w, safe.w))
        h = max(min_h, min(valid.h, safe.h))
        max_x = safe.x + safe.w - w
        max_y = safe.y + safe.h - h
        x = min(max(valid.x, safe.x), max_x)
        y = min(max(valid.y, safe.y), max_y)
        return Bounds(round(x, 6), round(y, 6), round(w, 6), round(h, 6))


@dataclass(frozen=True, slots=True)
class RecipePanelSpec:
    """Declarative specification for one panel in a local Rex workspace recipe."""

    panel_id: str
    label: str
    placement: PanelPlacement
    command: tuple[str, ...]
    bounds: Bounds | None = None
    evidence_identity: EvidenceIdentity | None = None
    follow_progress: bool = False
    pin_evidence: bool = False
    expected_creator: str = DEFAULT_EXPECTED_CREATOR
    split_direction: SplitDirection = SplitDirection.HORIZONTAL
    split_side: SplitSide = SplitSide.AFTER
    split_ratio: float | None = None
    cwd: str | None = None
    env: tuple[tuple[str, str | int | float | bool | None], ...] = ()
    keep_open: bool = True
    selected_case_id: str | None = None
    source_ref: str | None = None

    def __post_init__(self) -> None:
        clean_panel_id = _validate_semantic_id(self.panel_id, "panel_id")
        try:
            clean_label = validate_block_label(self.label, stage="recipe_panel")
        except RexLayerError as exc:
            raise WorkspaceRecipeValidationError(exc.code, "validation", exc.detail) from exc

        if isinstance(self.placement, PanelPlacement):
            clean_placement = self.placement
        elif type(self.placement) is str and self.placement in {p.value for p in PanelPlacement}:
            clean_placement = PanelPlacement(self.placement)
        else:
            raise WorkspaceRecipeValidationError(
                "invalid_placement",
                "validation",
                f"placement must be 'floating', 'split', or 'tab' (got {self.placement!r}).",
            )

        clean_command = _validate_command(self.command)

        if self.bounds is not None:
            try:
                clean_bounds: Bounds | None = Bounds.from_any(self.bounds)
            except RexLayerError as exc:
                raise WorkspaceRecipeValidationError(exc.code, "validation", exc.detail) from exc
        elif clean_placement is PanelPlacement.FLOATING:
            clean_bounds = DEFAULT_GLYPH_PANEL_BOUNDS
        else:
            clean_bounds = None

        if self.evidence_identity is None:
            clean_evidence: EvidenceIdentity | None = None
        elif isinstance(self.evidence_identity, EvidenceIdentity):
            clean_evidence = self.evidence_identity
        elif isinstance(self.evidence_identity, Mapping):
            try:
                clean_evidence = EvidenceIdentity.from_dict(self.evidence_identity)
            except (TypeError, ValueError) as exc:
                raise WorkspaceRecipeValidationError(
                    "invalid_evidence_identity", "validation", str(exc)
                ) from exc
        else:
            raise WorkspaceRecipeValidationError(
                "invalid_evidence_identity",
                "validation",
                "evidence_identity must be an EvidenceIdentity, mapping, or None.",
            )

        if type(self.follow_progress) is not bool:
            raise WorkspaceRecipeValidationError(
                "invalid_follow_progress", "validation", "follow_progress must be a boolean."
            )
        if type(self.pin_evidence) is not bool:
            raise WorkspaceRecipeValidationError(
                "invalid_pin_evidence", "validation", "pin_evidence must be a boolean."
            )
        if self.pin_evidence and clean_evidence is None:
            raise WorkspaceRecipeValidationError(
                "pin_requires_evidence",
                "validation",
                "pin_evidence=True requires a non-null EvidenceIdentity.",
            )

        clean_creator = _validate_creator(self.expected_creator)

        if isinstance(self.split_direction, SplitDirection):
            clean_direction = self.split_direction
        elif type(self.split_direction) is str and self.split_direction in {
            d.value for d in SplitDirection
        }:
            clean_direction = SplitDirection(self.split_direction)
        else:
            raise WorkspaceRecipeValidationError(
                "invalid_split_direction",
                "validation",
                f"split_direction must be 'horizontal' or 'vertical' (got {self.split_direction!r}).",
            )

        if isinstance(self.split_side, SplitSide):
            clean_side = self.split_side
        elif type(self.split_side) is str and self.split_side in {s.value for s in SplitSide}:
            clean_side = SplitSide(self.split_side)
        else:
            raise WorkspaceRecipeValidationError(
                "invalid_split_side",
                "validation",
                f"split_side must be 'before' or 'after' (got {self.split_side!r}).",
            )

        clean_ratio: float | None = None
        if self.split_ratio is not None:
            if isinstance(self.split_ratio, bool) or not isinstance(self.split_ratio, (int, float)):
                raise WorkspaceRecipeValidationError(
                    "invalid_split_ratio", "validation", "split_ratio must be a finite number."
                )
            numeric_ratio = float(self.split_ratio)
            if not math.isfinite(numeric_ratio) or not (0.0 < numeric_ratio < 1.0):
                raise WorkspaceRecipeValidationError(
                    "invalid_split_ratio",
                    "validation",
                    f"split_ratio must be strictly between 0 and 1 (got {numeric_ratio}).",
                )
            clean_ratio = numeric_ratio

        clean_cwd: str | None = None
        if self.cwd is not None:
            if type(self.cwd) is not str or not self.cwd or "\x00" in self.cwd or _has_control_chars(self.cwd):
                raise WorkspaceRecipeValidationError(
                    "invalid_cwd", "validation", "cwd must be a valid path string without control chars."
                )
            clean_cwd = self.cwd

        clean_env = _normalize_env(self.env)

        if type(self.keep_open) is not bool:
            raise WorkspaceRecipeValidationError(
                "invalid_keep_open", "validation", "keep_open must be a boolean."
            )

        clean_case = (
            _validate_semantic_id(self.selected_case_id, "selected_case_id")
            if self.selected_case_id is not None
            else None
        )

        clean_source_ref: str | None = None
        if self.source_ref is not None:
            clean_source_ref = _validate_semantic_id(
                self.source_ref,
                "source_ref",
                allow_whitespace=False,
                reject_ephemeral_position=False,
                max_chars=512,
            )

        object.__setattr__(self, "panel_id", clean_panel_id)
        object.__setattr__(self, "label", clean_label)
        object.__setattr__(self, "placement", clean_placement)
        object.__setattr__(self, "command", clean_command)
        object.__setattr__(self, "bounds", clean_bounds)
        object.__setattr__(self, "evidence_identity", clean_evidence)
        object.__setattr__(self, "expected_creator", clean_creator)
        object.__setattr__(self, "split_direction", clean_direction)
        object.__setattr__(self, "split_side", clean_side)
        object.__setattr__(self, "split_ratio", clean_ratio)
        object.__setattr__(self, "cwd", clean_cwd)
        object.__setattr__(self, "env", clean_env)
        object.__setattr__(self, "selected_case_id", clean_case)
        object.__setattr__(self, "source_ref", clean_source_ref)

    def env_dict(self) -> dict[str, str | int | float | bool | None] | None:
        return dict(self.env) if self.env else None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "panel_id": self.panel_id,
            "label": self.label,
            "placement": self.placement.value,
            "bounds": self.bounds.to_list() if self.bounds is not None else None,
            "command": list(self.command),
            "evidence_identity": (
                self.evidence_identity.to_dict() if self.evidence_identity is not None else None
            ),
            "follow_progress": self.follow_progress,
            "pin_evidence": self.pin_evidence,
            "expected_creator": self.expected_creator,
            "split_direction": self.split_direction.value,
            "split_side": self.split_side.value,
            "keep_open": self.keep_open,
        }
        if self.split_ratio is not None:
            payload["split_ratio"] = self.split_ratio
        if self.cwd is not None:
            payload["cwd"] = self.cwd
        if self.env:
            payload["env"] = dict(self.env)
        if self.selected_case_id is not None:
            payload["selected_case_id"] = self.selected_case_id
        if self.source_ref is not None:
            payload["source_ref"] = self.source_ref
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> RecipePanelSpec:
        if not isinstance(raw, Mapping):
            raise WorkspaceRecipeValidationError(
                "invalid_panel", "validation", "Panel entry must be a JSON object."
            )
        required = {"panel_id", "label", "placement", "command"}
        missing = sorted(required - set(raw.keys()))
        if missing:
            raise WorkspaceRecipeValidationError(
                "invalid_panel",
                "validation",
                f"RecipePanelSpec missing required fields: {', '.join(missing)}.",
            )
        return cls(
            panel_id=raw["panel_id"],
            label=raw["label"],
            placement=raw["placement"],
            command=raw["command"],
            bounds=raw.get("bounds"),
            evidence_identity=raw.get("evidence_identity"),
            follow_progress=raw.get("follow_progress", False),
            pin_evidence=raw.get("pin_evidence", False),
            expected_creator=raw.get("expected_creator", DEFAULT_EXPECTED_CREATOR),
            split_direction=raw.get("split_direction", SplitDirection.HORIZONTAL),
            split_side=raw.get("split_side", SplitSide.AFTER),
            split_ratio=raw.get("split_ratio"),
            cwd=raw.get("cwd"),
            env=raw.get("env"),
            keep_open=raw.get("keep_open", True),
            selected_case_id=raw.get("selected_case_id"),
            source_ref=raw.get("source_ref"),
        )


@dataclass(frozen=True, slots=True)
class SelectionPanelProjection:
    """Semantic panel projection shared by Manager, TUI, and Mac app (no row/coordinate IDs)."""

    panel_id: str
    label: str
    placement: str
    evidence_identity: EvidenceIdentity | None
    follow_progress: bool
    pin_evidence: bool
    selected_case_id: str | None = None
    block_id: str | None = None
    layer_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "panel_id": self.panel_id,
            "label": self.label,
            "placement": self.placement,
            "evidence_identity": (
                self.evidence_identity.to_dict() if self.evidence_identity is not None else None
            ),
            "follow_progress": self.follow_progress,
            "pin_evidence": self.pin_evidence,
            "selected_case_id": self.selected_case_id,
        }
        if self.block_id is not None:
            out["block_id"] = self.block_id
        if self.layer_id is not None:
            out["layer_id"] = self.layer_id
        return out


@dataclass(frozen=True, slots=True)
class WorkspaceSelectionView:
    """Registered selection projection shared consistently across Manager, TUI, and Mac app.

    Preserves exact ``EvidenceIdentity``, ``selected_case_id``, and ``recipe_revision`` with
    zero row-number or screen-coordinate identity.
    """

    recipe_id: str
    recipe_name: str
    recipe_revision: int
    project_id: str
    session_label: str
    selected_case_id: str | None
    disabled: bool
    panels: tuple[SelectionPanelProjection, ...]
    schema: str = WORKSPACE_SELECTION_VIEW_SCHEMA
    registered_surfaces: tuple[str, ...] = REGISTERED_SELECTION_SURFACES
    surface: str | None = None
    projection_sha256: str = ""

    def __post_init__(self) -> None:
        if self.surface is not None and self.surface not in REGISTERED_SELECTION_SURFACES:
            raise WorkspaceRecipeValidationError(
                "invalid_surface",
                "selection_view",
                f"surface must be one of {REGISTERED_SELECTION_SURFACES} (got {self.surface!r}).",
            )
        semantic_body = {
            "schema": self.schema,
            "recipe_id": self.recipe_id,
            "recipe_name": self.recipe_name,
            "recipe_revision": self.recipe_revision,
            "project_id": self.project_id,
            "session_label": self.session_label,
            "selected_case_id": self.selected_case_id,
            "disabled": self.disabled,
            "panels": [panel.to_dict() for panel in self.panels],
        }
        digest = compute_content_sha256(semantic_body)
        object.__setattr__(self, "projection_sha256", digest)

    def for_surface(self, surface: str) -> WorkspaceSelectionView:
        """Project the exact same semantic selection for ``manager``, ``tui``, or ``mac_app``."""
        return replace(self, surface=surface)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema": self.schema,
            "recipe_id": self.recipe_id,
            "recipe_name": self.recipe_name,
            "recipe_revision": self.recipe_revision,
            "project_id": self.project_id,
            "session_label": self.session_label,
            "selected_case_id": self.selected_case_id,
            "disabled": self.disabled,
            "registered_surfaces": list(self.registered_surfaces),
            "panels": [panel.to_dict() for panel in self.panels],
            "projection_sha256": self.projection_sha256,
        }
        if self.surface is not None:
            out["surface"] = self.surface
        return out


@dataclass(frozen=True, slots=True)
class WorkspaceRecipe:
    """Editable named local Rex workspace recipe (``schema: synth.rex-workspace-recipe.v1``)."""

    recipe_id: str
    name: str
    project_id: str
    expected_server_id: str
    session_label: str
    panels: tuple[RecipePanelSpec, ...] = ()
    shortcut: str | None = None
    return_to_prior_editor: bool = True
    disabled: bool = False
    schema: str = WORKSPACE_RECIPE_SCHEMA
    revision: int = 1
    selected_case_id: str | None = None
    updated_at: str | None = None

    def __post_init__(self) -> None:
        if self.schema != WORKSPACE_RECIPE_SCHEMA:
            raise WorkspaceRecipeValidationError(
                "invalid_schema",
                "validation",
                f"WorkspaceRecipe schema must be {WORKSPACE_RECIPE_SCHEMA!r} (got {self.schema!r}).",
            )
        clean_recipe_id = _validate_semantic_id(self.recipe_id, "recipe_id")
        clean_name = _validate_semantic_id(
            self.name,
            "name",
            allow_whitespace=True,
            reject_ephemeral_position=False,
            max_chars=_MAX_NAME_CHARS,
        )
        clean_project_id = _validate_semantic_id(
            self.project_id, "project_id", reject_ephemeral_position=False
        )
        clean_server_id = _validate_semantic_id(
            self.expected_server_id,
            "expected_server_id",
            reject_ephemeral_position=False,
            max_chars=512,
        )
        try:
            clean_session_label = validate_block_label(self.session_label, stage="recipe")
        except RexLayerError as exc:
            raise WorkspaceRecipeValidationError(exc.code, "validation", exc.detail) from exc

        clean_shortcut: str | None = None
        if self.shortcut is not None:
            clean_shortcut = _validate_semantic_id(
                self.shortcut,
                "shortcut",
                allow_whitespace=False,
                reject_ephemeral_position=False,
                max_chars=_MAX_SHORTCUT_CHARS,
            )

        if type(self.return_to_prior_editor) is not bool:
            raise WorkspaceRecipeValidationError(
                "invalid_return_to_prior_editor",
                "validation",
                "return_to_prior_editor must be a boolean.",
            )
        if type(self.disabled) is not bool:
            raise WorkspaceRecipeValidationError(
                "invalid_disabled", "validation", "disabled must be a boolean."
            )
        if type(self.revision) is not int or self.revision < 1:
            raise WorkspaceRecipeValidationError(
                "invalid_revision", "validation", "revision must be a positive integer."
            )

        clean_case = (
            _validate_semantic_id(self.selected_case_id, "selected_case_id")
            if self.selected_case_id is not None
            else None
        )

        if isinstance(self.panels, (str, bytes)) or not isinstance(self.panels, Sequence):
            raise WorkspaceRecipeValidationError(
                "invalid_panels", "validation", "panels must be a sequence of RecipePanelSpec."
            )
        normalized_panels: list[RecipePanelSpec] = []
        seen_panel_ids: set[str] = set()
        seen_labels: set[str] = set()
        for raw_panel in self.panels:
            panel = (
                raw_panel
                if isinstance(raw_panel, RecipePanelSpec)
                else RecipePanelSpec.from_dict(raw_panel)
            )
            if panel.panel_id in seen_panel_ids:
                raise WorkspaceRecipeValidationError(
                    "duplicate_panel_id",
                    "validation",
                    f"Duplicate panel_id {panel.panel_id!r} in recipe {clean_name!r}.",
                )
            if panel.label in seen_labels:
                raise WorkspaceRecipeValidationError(
                    "duplicate_panel_label",
                    "validation",
                    f"Duplicate panel label {panel.label!r} in recipe {clean_name!r}.",
                )
            seen_panel_ids.add(panel.panel_id)
            seen_labels.add(panel.label)
            normalized_panels.append(panel)

        object.__setattr__(self, "recipe_id", clean_recipe_id)
        object.__setattr__(self, "name", clean_name)
        object.__setattr__(self, "project_id", clean_project_id)
        object.__setattr__(self, "expected_server_id", clean_server_id)
        object.__setattr__(self, "session_label", clean_session_label)
        object.__setattr__(self, "shortcut", clean_shortcut)
        object.__setattr__(self, "panels", tuple(normalized_panels))
        object.__setattr__(self, "selected_case_id", clean_case)

    def export_selection_view(
        self,
        *,
        surface: str | None = None,
        selected_case_id: str | None = None,
        panel_bindings: Mapping[str, Mapping[str, str | None]] | None = None,
    ) -> WorkspaceSelectionView:
        """Build the registered semantic selection view for Manager, TUI, and Mac app."""
        return export_selection_view(
            self,
            surface=surface,
            selected_case_id=selected_case_id,
            panel_bindings=panel_bindings,
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": self.schema,
            "recipe_id": self.recipe_id,
            "name": self.name,
            "project_id": self.project_id,
            "expected_server_id": self.expected_server_id,
            "session_label": self.session_label,
            "shortcut": self.shortcut,
            "panels": [panel.to_dict() for panel in self.panels],
            "return_to_prior_editor": self.return_to_prior_editor,
            "disabled": self.disabled,
            "revision": self.revision,
        }
        if self.selected_case_id is not None:
            payload["selected_case_id"] = self.selected_case_id
        if self.updated_at is not None:
            payload["updated_at"] = self.updated_at
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> WorkspaceRecipe:
        if not isinstance(raw, Mapping):
            raise WorkspaceRecipeValidationError(
                "invalid_recipe", "validation", "WorkspaceRecipe payload must be a JSON object."
            )
        required = {
            "schema",
            "recipe_id",
            "name",
            "project_id",
            "expected_server_id",
            "session_label",
            "panels",
        }
        missing = sorted(required - set(raw.keys()))
        if missing:
            raise WorkspaceRecipeValidationError(
                "invalid_recipe",
                "validation",
                f"WorkspaceRecipe missing required fields: {', '.join(missing)}.",
            )
        return cls(
            schema=raw["schema"],
            recipe_id=raw["recipe_id"],
            name=raw["name"],
            project_id=raw["project_id"],
            expected_server_id=raw["expected_server_id"],
            session_label=raw["session_label"],
            shortcut=raw.get("shortcut"),
            panels=raw["panels"],
            return_to_prior_editor=raw.get("return_to_prior_editor", True),
            disabled=raw.get("disabled", False),
            revision=raw.get("revision", 1),
            selected_case_id=raw.get("selected_case_id"),
            updated_at=raw.get("updated_at"),
        )


def export_selection_view(
    recipe: WorkspaceRecipe,
    *,
    surface: str | None = None,
    selected_case_id: str | None = None,
    panel_bindings: Mapping[str, Mapping[str, str | None]] | None = None,
) -> WorkspaceSelectionView:
    """Export the registered selection projection shared by Manager, TUI, and Mac app."""
    if not isinstance(recipe, WorkspaceRecipe):
        raise WorkspaceRecipeValidationError(
            "invalid_recipe", "selection_view", "recipe must be a WorkspaceRecipe instance."
        )
    effective_case = (
        _validate_semantic_id(selected_case_id, "selected_case_id")
        if selected_case_id is not None
        else recipe.selected_case_id
    )
    projected_panels: list[SelectionPanelProjection] = []
    for panel in recipe.panels:
        binding = panel_bindings.get(panel.panel_id) if panel_bindings is not None else None
        panel_case = panel.selected_case_id if panel.selected_case_id is not None else effective_case
        projected_panels.append(
            SelectionPanelProjection(
                panel_id=panel.panel_id,
                label=panel.label,
                placement=panel.placement.value,
                evidence_identity=panel.evidence_identity,
                follow_progress=panel.follow_progress,
                pin_evidence=panel.pin_evidence,
                selected_case_id=panel_case,
                block_id=binding.get("block_id") if isinstance(binding, Mapping) else None,
                layer_id=binding.get("layer_id") if isinstance(binding, Mapping) else None,
            )
        )
    return WorkspaceSelectionView(
        recipe_id=recipe.recipe_id,
        recipe_name=recipe.name,
        recipe_revision=recipe.revision,
        project_id=recipe.project_id,
        session_label=recipe.session_label,
        selected_case_id=effective_case,
        disabled=recipe.disabled,
        panels=tuple(projected_panels),
        surface=surface,
    )


# ---------------------------------------------------------------------------
# Recovery, Owned Receipt, Preview, Apply & Rollback Results
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RecoveryOutcome:
    """Typed recovery record for deleted source/block, replaced client, display change, or fallback."""

    kind: RecoveryKind
    detail: str
    panel_id: str | None = None
    block_id: str | None = None
    previous_client_id: str | None = None
    current_client_id: str | None = None
    source_ref: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "kind": self.kind.value,
            "detail": self.detail,
        }
        if self.panel_id is not None:
            out["panel_id"] = self.panel_id
        if self.block_id is not None:
            out["block_id"] = self.block_id
        if self.previous_client_id is not None:
            out["previous_client_id"] = self.previous_client_id
        if self.current_client_id is not None:
            out["current_client_id"] = self.current_client_id
        if self.source_ref is not None:
            out["source_ref"] = self.source_ref
        return out


@dataclass(frozen=True, slots=True)
class OwnedPanelEntry:
    """Single block/layer owned by an applied workspace recipe."""

    panel_id: str
    label: str
    block_id: str
    placement: str
    expected_creator: str = DEFAULT_EXPECTED_CREATOR
    layer_id: str | None = None
    window_id: str | None = None
    owner_client_id: str | None = None
    bounds: Bounds | None = None
    evidence_identity: EvidenceIdentity | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "panel_id": self.panel_id,
            "label": self.label,
            "block_id": self.block_id,
            "placement": self.placement,
            "expected_creator": self.expected_creator,
            "layer_id": self.layer_id,
            "window_id": self.window_id,
            "owner_client_id": self.owner_client_id,
            "bounds": self.bounds.to_list() if self.bounds is not None else None,
            "evidence_identity": (
                self.evidence_identity.to_dict() if self.evidence_identity is not None else None
            ),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> OwnedPanelEntry:
        if not isinstance(raw, Mapping):
            raise WorkspaceRecipeStorageError(
                "receipt_corrupt", "receipt", "OwnedPanelEntry must be a JSON object."
            )
        bounds_raw = raw.get("bounds")
        ev_raw = raw.get("evidence_identity")
        return cls(
            panel_id=str(raw["panel_id"]),
            label=str(raw["label"]),
            block_id=str(raw["block_id"]),
            placement=str(raw["placement"]),
            expected_creator=str(raw.get("expected_creator", DEFAULT_EXPECTED_CREATOR)),
            layer_id=raw.get("layer_id") if isinstance(raw.get("layer_id"), str) else None,
            window_id=raw.get("window_id") if isinstance(raw.get("window_id"), str) else None,
            owner_client_id=(
                raw.get("owner_client_id") if isinstance(raw.get("owner_client_id"), str) else None
            ),
            bounds=Bounds.from_any(bounds_raw) if bounds_raw is not None else None,
            evidence_identity=EvidenceIdentity.from_dict(ev_raw) if isinstance(ev_raw, Mapping) else None,
        )


@dataclass(frozen=True, slots=True)
class OwnedPlacementReceipt:
    """Durable 0o600 receipt tracking ONLY blocks/layers owned by a specific recipe."""

    receipt_id: str
    recipe_id: str
    recipe_name: str
    recipe_revision: int
    project_id: str
    server_id: str
    session_id: str
    session_label: str
    owned_panels: tuple[OwnedPanelEntry, ...]
    client_id: str | None = None
    prior_focused_block_id: str | None = None
    display_fingerprint: str | None = None
    updated_at: str = ""
    schema: str = OWNED_PLACEMENT_RECEIPT_SCHEMA

    def owned_block_ids(self) -> frozenset[str]:
        return frozenset(entry.block_id for entry in self.owned_panels)

    def owned_layer_ids(self) -> frozenset[str]:
        return frozenset(entry.layer_id for entry in self.owned_panels if entry.layer_id is not None)

    def panel_by_id(self, panel_id: str) -> OwnedPanelEntry | None:
        for entry in self.owned_panels:
            if entry.panel_id == panel_id:
                return entry
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "receipt_id": self.receipt_id,
            "recipe_id": self.recipe_id,
            "recipe_name": self.recipe_name,
            "recipe_revision": self.recipe_revision,
            "project_id": self.project_id,
            "server_id": self.server_id,
            "session_id": self.session_id,
            "session_label": self.session_label,
            "client_id": self.client_id,
            "prior_focused_block_id": self.prior_focused_block_id,
            "display_fingerprint": self.display_fingerprint,
            "owned_panels": [entry.to_dict() for entry in self.owned_panels],
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> OwnedPlacementReceipt:
        if not isinstance(raw, Mapping):
            raise WorkspaceRecipeStorageError(
                "receipt_corrupt", "receipt", "Receipt payload must be a JSON object."
            )
        if raw.get("schema") != OWNED_PLACEMENT_RECEIPT_SCHEMA:
            raise WorkspaceRecipeStorageError(
                "receipt_corrupt",
                "receipt",
                f"Unexpected receipt schema: {raw.get('schema')!r}.",
            )
        panels_raw = raw.get("owned_panels")
        if not isinstance(panels_raw, list):
            raise WorkspaceRecipeStorageError(
                "receipt_corrupt", "receipt", "Receipt missing 'owned_panels' list."
            )
        return cls(
            schema=str(raw["schema"]),
            receipt_id=str(raw["receipt_id"]),
            recipe_id=str(raw["recipe_id"]),
            recipe_name=str(raw["recipe_name"]),
            recipe_revision=int(raw["recipe_revision"]),
            project_id=str(raw["project_id"]),
            server_id=str(raw["server_id"]),
            session_id=str(raw["session_id"]),
            session_label=str(raw["session_label"]),
            client_id=raw.get("client_id") if isinstance(raw.get("client_id"), str) else None,
            prior_focused_block_id=(
                raw.get("prior_focused_block_id")
                if isinstance(raw.get("prior_focused_block_id"), str)
                else None
            ),
            display_fingerprint=(
                raw.get("display_fingerprint")
                if isinstance(raw.get("display_fingerprint"), str)
                else None
            ),
            owned_panels=tuple(OwnedPanelEntry.from_dict(item) for item in panels_raw),
            updated_at=str(raw.get("updated_at", "")),
        )


@dataclass(frozen=True, slots=True)
class ServerIdentity:
    """Verified local Rex server identity and capability summary."""

    server_id: str
    host_id: str | None
    instance_id: str | None
    api_revision: int
    is_remote: bool
    transport: str
    supports_floating_layers: bool
    supports_detach_block: bool
    supports_focus_history: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "server_id": self.server_id,
            "host_id": self.host_id,
            "instance_id": self.instance_id,
            "api_revision": self.api_revision,
            "is_remote": self.is_remote,
            "transport": self.transport,
            "supports_floating_layers": self.supports_floating_layers,
            "supports_detach_block": self.supports_detach_block,
            "supports_focus_history": self.supports_focus_history,
        }


@dataclass(frozen=True, slots=True)
class PlannedPanelAction:
    """Strictly observational plan entry for one panel produced by ``preview_recipe``."""

    panel_id: str
    label: str
    requested_placement: PanelPlacement
    effective_placement: str
    action: PanelActionKind
    existing_block_id: str | None = None
    existing_layer_id: str | None = None
    target_bounds: Bounds | None = None
    capability_fallback: bool = False
    fallback_reason: str | None = None
    recovery_note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "panel_id": self.panel_id,
            "label": self.label,
            "requested_placement": self.requested_placement.value,
            "effective_placement": self.effective_placement,
            "action": self.action.value,
            "capability_fallback": self.capability_fallback,
        }
        if self.existing_block_id is not None:
            out["existing_block_id"] = self.existing_block_id
        if self.existing_layer_id is not None:
            out["existing_layer_id"] = self.existing_layer_id
        if self.target_bounds is not None:
            out["target_bounds"] = self.target_bounds.to_list()
        if self.fallback_reason is not None:
            out["fallback_reason"] = self.fallback_reason
        if self.recovery_note is not None:
            out["recovery_note"] = self.recovery_note
        return out


@dataclass(frozen=True, slots=True)
class RecipePreview:
    """Observational dry-run preview of applying a workspace recipe (zero Rex mutations)."""

    recipe_id: str
    recipe_name: str
    recipe_revision: int
    project_id: str
    server_id: str
    session_id: str | None
    session_label: str
    api_revision: int
    disabled: bool
    actions: tuple[PlannedPanelAction, ...]
    recovery_outcomes: tuple[RecoveryOutcome, ...]
    warnings: tuple[str, ...]
    selection_view: WorkspaceSelectionView
    mutating_calls: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "recipe_id": self.recipe_id,
            "recipe_name": self.recipe_name,
            "recipe_revision": self.recipe_revision,
            "project_id": self.project_id,
            "server_id": self.server_id,
            "session_id": self.session_id,
            "session_label": self.session_label,
            "api_revision": self.api_revision,
            "disabled": self.disabled,
            "mutating_calls": self.mutating_calls,
            "actions": [item.to_dict() for item in self.actions],
            "recovery_outcomes": [item.to_dict() for item in self.recovery_outcomes],
            "warnings": list(self.warnings),
            "selection_view": self.selection_view.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class AppliedPanelOutcome:
    """Concrete outcome for one panel after ``apply_recipe``."""

    panel_id: str
    label: str
    action: PanelActionKind
    effective_placement: str
    block_id: str | None = None
    layer_id: str | None = None
    window_id: str | None = None
    bounds: Bounds | None = None
    idempotency_key: str | None = None
    owner_client_id: str | None = None
    capability_fallback: bool = False
    fallback_text: str | None = None
    fallback_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "panel_id": self.panel_id,
            "label": self.label,
            "action": self.action.value,
            "effective_placement": self.effective_placement,
            "capability_fallback": self.capability_fallback,
        }
        if self.block_id is not None:
            out["block_id"] = self.block_id
        if self.layer_id is not None:
            out["layer_id"] = self.layer_id
        if self.window_id is not None:
            out["window_id"] = self.window_id
        if self.bounds is not None:
            out["bounds"] = self.bounds.to_list()
        if self.idempotency_key is not None:
            out["idempotency_key"] = self.idempotency_key
        if self.owner_client_id is not None:
            out["owner_client_id"] = self.owner_client_id
        if self.fallback_text is not None:
            out["fallback_text"] = self.fallback_text
        if self.fallback_reason is not None:
            out["fallback_reason"] = self.fallback_reason
        return out


@dataclass(frozen=True, slots=True)
class RecipeApplyResult:
    """Structured result of idempotently applying or resuming a workspace recipe."""

    recipe_id: str
    recipe_name: str
    recipe_revision: int
    project_id: str
    server_id: str
    session_id: str
    status: str
    panels: tuple[AppliedPanelOutcome, ...]
    receipt: OwnedPlacementReceipt | None
    recovery_outcomes: tuple[RecoveryOutcome, ...]
    prior_focused_block_id: str | None
    selection_view: WorkspaceSelectionView

    def panel_outcome(self, panel_id: str) -> AppliedPanelOutcome | None:
        for item in self.panels:
            if item.panel_id == panel_id:
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "recipe_id": self.recipe_id,
            "recipe_name": self.recipe_name,
            "recipe_revision": self.recipe_revision,
            "project_id": self.project_id,
            "server_id": self.server_id,
            "session_id": self.session_id,
            "status": self.status,
            "panels": [item.to_dict() for item in self.panels],
            "receipt": self.receipt.to_dict() if self.receipt is not None else None,
            "recovery_outcomes": [item.to_dict() for item in self.recovery_outcomes],
            "prior_focused_block_id": self.prior_focused_block_id,
            "selection_view": self.selection_view.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class RollbackResult:
    """Structured result of owned-only rollback (closing or detaching recipe-owned panels)."""

    recipe_id: str
    recipe_name: str
    session_id: str
    mode: RollbackMode
    removed_block_ids: tuple[str, ...]
    removed_layer_ids: tuple[str, ...]
    skipped_foreign_block_ids: tuple[str, ...]
    missing_block_ids: tuple[str, ...]
    focus_reversed: bool
    focused_block_after: str | None
    recovery_outcomes: tuple[RecoveryOutcome, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "recipe_id": self.recipe_id,
            "recipe_name": self.recipe_name,
            "session_id": self.session_id,
            "mode": self.mode.value,
            "removed_block_ids": list(self.removed_block_ids),
            "removed_layer_ids": list(self.removed_layer_ids),
            "skipped_foreign_block_ids": list(self.skipped_foreign_block_ids),
            "missing_block_ids": list(self.missing_block_ids),
            "focus_reversed": self.focus_reversed,
            "focused_block_after": self.focused_block_after,
            "recovery_outcomes": [item.to_dict() for item in self.recovery_outcomes],
        }


@dataclass(frozen=True, slots=True)
class DisableRestoreResult:
    """Result of disabling a workspace recipe and restoring the prior workspace state."""

    recipe: WorkspaceRecipe
    rollback: RollbackResult

    def to_dict(self) -> dict[str, Any]:
        return {
            "recipe": self.recipe.to_dict(),
            "rollback": self.rollback.to_dict(),
        }


# ---------------------------------------------------------------------------
# Atomic 0o600 Stores
# ---------------------------------------------------------------------------


class WorkspaceRecipeStore:
    """Atomic ``0o600`` JSON store for editable named local Rex workspace recipes."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def _load_raw(self) -> dict[str, WorkspaceRecipe]:
        data = _read_regular_json(self.path)
        if data is None:
            return {}
        if data.get("schema") != WORKSPACE_RECIPE_STORE_SCHEMA:
            raise WorkspaceRecipeStorageError(
                "store_corrupt",
                "storage",
                f"Unexpected recipe store schema: {data.get('schema')!r}.",
            )
        raw_recipes = data.get("recipes")
        if not isinstance(raw_recipes, dict):
            raise WorkspaceRecipeStorageError(
                "store_corrupt", "storage", "Recipe store missing 'recipes' mapping."
            )
        loaded: dict[str, WorkspaceRecipe] = {}
        for recipe_id, item in raw_recipes.items():
            recipe = WorkspaceRecipe.from_dict(item)
            if recipe.recipe_id != recipe_id:
                raise WorkspaceRecipeStorageError(
                    "store_corrupt",
                    "storage",
                    f"Recipe key {recipe_id!r} does not match recipe_id {recipe.recipe_id!r}.",
                )
            loaded[recipe.recipe_id] = recipe
        return loaded

    def _persist(self, recipes: Mapping[str, WorkspaceRecipe]) -> None:
        payload = {
            "schema": WORKSPACE_RECIPE_STORE_SCHEMA,
            "updated_at": _utc_now(),
            "recipes": {
                recipe_id: recipe.to_dict()
                for recipe_id, recipe in sorted(recipes.items(), key=lambda pair: pair[0])
            },
        }
        _atomic_write_json_0600(self.path, payload)

    def save(self, recipe: WorkspaceRecipe) -> WorkspaceRecipe:
        """Create or update a named workspace recipe atomically at ``0o600``."""
        if not isinstance(recipe, WorkspaceRecipe):
            raise WorkspaceRecipeValidationError(
                "invalid_recipe", "store", "save() requires a WorkspaceRecipe instance."
            )
        recipes = self._load_raw()
        for existing in recipes.values():
            if existing.name == recipe.name and existing.recipe_id != recipe.recipe_id:
                raise WorkspaceRecipeValidationError(
                    "duplicate_recipe_name",
                    "store",
                    f"Recipe name {recipe.name!r} is already used by recipe_id {existing.recipe_id!r}.",
                )
        prior = recipes.get(recipe.recipe_id)
        next_revision = (
            max(recipe.revision, prior.revision + 1) if prior is not None else recipe.revision
        )
        stored = replace(recipe, revision=next_revision, updated_at=_utc_now())
        recipes[stored.recipe_id] = stored
        self._persist(recipes)
        return stored

    def get(self, name_or_id: str) -> WorkspaceRecipe | None:
        """Fetch a recipe by exact ``recipe_id`` or unique ``name``."""
        if type(name_or_id) is not str or not name_or_id.strip():
            return None
        recipes = self._load_raw()
        if name_or_id in recipes:
            return recipes[name_or_id]
        for recipe in recipes.values():
            if recipe.name == name_or_id:
                return recipe
        return None

    def require(self, name_or_id: str) -> WorkspaceRecipe:
        """Fetch a recipe by ``name`` or ``recipe_id``, raising ``RecipeNotFoundError`` if absent."""
        found = self.get(name_or_id)
        if found is None:
            raise RecipeNotFoundError(name_or_id)
        return found

    def list_recipes(
        self,
        *,
        project_id: str | None = None,
        include_disabled: bool = True,
    ) -> tuple[WorkspaceRecipe, ...]:
        """List saved recipes sorted deterministically by ``(name, recipe_id)``."""
        recipes = self._load_raw().values()
        filtered = [
            recipe
            for recipe in recipes
            if (project_id is None or recipe.project_id == project_id)
            and (include_disabled or not recipe.disabled)
        ]
        filtered.sort(key=lambda item: (item.name, item.recipe_id))
        return tuple(filtered)

    def edit(self, name_or_id: str, **updates: Any) -> WorkspaceRecipe:
        """Edit an existing recipe, bump its revision, and persist atomically at ``0o600``."""
        editable_fields = {
            "name",
            "expected_server_id",
            "session_label",
            "shortcut",
            "panels",
            "return_to_prior_editor",
            "disabled",
            "selected_case_id",
        }
        unknown = sorted(set(updates.keys()) - editable_fields)
        if unknown:
            raise WorkspaceRecipeValidationError(
                "invalid_edit_fields",
                "store",
                f"Unsupported edit fields: {', '.join(unknown)}.",
            )
        current = self.require(name_or_id)
        updated = replace(
            current,
            **updates,
            revision=current.revision + 1,
            updated_at=_utc_now(),
        )
        return self.save(updated)

    def set_disabled(self, name_or_id: str, disabled: bool) -> WorkspaceRecipe:
        """Enable or disable a saved recipe atomically."""
        if type(disabled) is not bool:
            raise WorkspaceRecipeValidationError(
                "invalid_disabled", "store", "disabled must be a boolean."
            )
        return self.edit(name_or_id, disabled=disabled)

    def select_case(self, name_or_id: str, selected_case_id: str | None) -> WorkspaceRecipe:
        """Update the recipe's registered semantic ``selected_case_id`` (never row/coordinate)."""
        if selected_case_id is not None:
            _validate_semantic_id(selected_case_id, "selected_case_id")
        return self.edit(name_or_id, selected_case_id=selected_case_id)

    def delete(self, name_or_id: str) -> bool:
        """Delete a saved recipe by ``name`` or ``recipe_id``."""
        recipes = self._load_raw()
        target = None
        if name_or_id in recipes:
            target = name_or_id
        else:
            for recipe_id, recipe in recipes.items():
                if recipe.name == name_or_id:
                    target = recipe_id
                    break
        if target is None:
            return False
        del recipes[target]
        self._persist(recipes)
        return True

    def export_selection_view(
        self,
        name_or_id: str,
        *,
        surface: str | None = None,
        selected_case_id: str | None = None,
    ) -> WorkspaceSelectionView:
        """Export the shared registered selection projection for Manager, TUI, and Mac app."""
        recipe = self.require(name_or_id)
        return recipe.export_selection_view(surface=surface, selected_case_id=selected_case_id)


class OwnedPlacementReceiptStore:
    """Atomic ``0o600`` per-recipe receipt store tracking only recipe-owned Rex blocks/layers."""

    def __init__(self, directory: Path | str) -> None:
        self.directory = Path(directory)

    def receipt_path(self, recipe_id: str) -> Path:
        clean_id = _validate_semantic_id(recipe_id, "recipe_id")
        digest = hashlib.sha256(clean_id.encode("utf-8")).hexdigest()[:32]
        return self.directory / f"receipt-{digest}.json"

    def load(self, recipe_id: str) -> OwnedPlacementReceipt | None:
        raw = _read_regular_json(self.receipt_path(recipe_id))
        if raw is None:
            return None
        return OwnedPlacementReceipt.from_dict(raw)

    def save(self, receipt: OwnedPlacementReceipt) -> OwnedPlacementReceipt:
        stored = replace(receipt, updated_at=_utc_now())
        _atomic_write_json_0600(self.receipt_path(stored.recipe_id), stored.to_dict())
        return stored

    def delete(self, recipe_id: str) -> bool:
        path = self.receipt_path(recipe_id)
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return False
        if stat.S_ISLNK(info.st_mode):
            raise WorkspaceRecipeStorageError(
                "store_symlink_refused", "receipt", "Receipt path must not be a symlink."
            )
        path.unlink(missing_ok=True)
        return True


# ---------------------------------------------------------------------------
# View Inspection Helpers
# ---------------------------------------------------------------------------


def _extract_focused_block(view: Mapping[str, Any]) -> str | None:
    top_focus = view.get("focused_block_id")
    if isinstance(top_focus, str) and top_focus:
        return top_focus
    active_window_id = view.get("active_window_id")
    windows = view.get("windows")
    if isinstance(windows, list):
        if isinstance(active_window_id, str):
            for win in windows:
                if isinstance(win, Mapping) and win.get("window_id") == active_window_id:
                    focused = win.get("focused_block_id")
                    if isinstance(focused, str) and focused:
                        return focused
        for win in windows:
            if isinstance(win, Mapping):
                focused = win.get("focused_block_id")
                if isinstance(focused, str) and focused:
                    return focused
    return None


def _extract_floating_layers(view: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}

    def _collect(raw_layers: Any, *, floating_only: bool) -> None:
        if not isinstance(raw_layers, list):
            return
        for item in raw_layers:
            if not isinstance(item, Mapping):
                continue
            if floating_only and item.get("kind") != "floating":
                continue
            lid = item.get("layer_id") or item.get("id")
            if isinstance(lid, str) and lid:
                found[lid] = dict(item)

    windows = view.get("windows")
    if isinstance(windows, list):
        for win in windows:
            if isinstance(win, Mapping):
                _collect(win.get("layers"), floating_only=True)
                _collect(win.get("floating_layers"), floating_only=False)
    _collect(view.get("layers"), floating_only=True)
    return found


def _extract_placed_block_ids(view: Mapping[str, Any]) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    windows = view.get("windows")
    if isinstance(windows, list):
        for win in windows:
            if not isinstance(win, Mapping):
                continue
            layers = win.get("layers")
            if not isinstance(layers, list):
                continue
            for layer in layers:
                if not isinstance(layer, Mapping):
                    continue
                blocks = layer.get("blocks")
                if not isinstance(blocks, list):
                    continue
                for block in blocks:
                    if isinstance(block, Mapping):
                        bid = block.get("block_id")
                        if isinstance(bid, str) and bid and bid not in seen:
                            seen.add(bid)
                            ordered.append(bid)
    return ordered


def _layer_bounds(layer: Mapping[str, Any]) -> Bounds | None:
    raw = layer.get("bounds")
    if raw is None:
        return None
    try:
        return Bounds.from_any(raw)
    except RexLayerError:
        return None


def _bounds_close(a: Bounds | None, b: Bounds | None) -> bool:
    if a is None or b is None:
        return a is b
    return (
        abs(a.x - b.x) <= _BOUNDS_EPSILON
        and abs(a.y - b.y) <= _BOUNDS_EPSILON
        and abs(a.w - b.w) <= _BOUNDS_EPSILON
        and abs(a.h - b.h) <= _BOUNDS_EPSILON
    )


def _render_panel_fallback_text(
    panel: RecipePanelSpec,
    reason: str,
    card: ComparisonCard | QuestionCard | None = None,
) -> str:
    if isinstance(card, ComparisonCard):
        return render_comparison_card_text(card)
    if isinstance(card, QuestionCard):
        return render_question_card_text(card)
    lines = [
        f"[workspace-panel] {panel.label} ({panel.panel_id})",
        f"Fallback: plain text ({reason})",
        f"Command: {' '.join(panel.command)}",
    ]
    if panel.evidence_identity is not None:
        ev = panel.evidence_identity
        lines.append(
            f"Evidence: workspace={ev.workspace_id} run={ev.run_id} "
            f"item={ev.item_id} rev={ev.revision} sha256={ev.short_sha256}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# WorkspaceRecipeRunner
# ---------------------------------------------------------------------------


class WorkspaceRecipeRunner:
    """Safe local runner for previewing, idempotently applying, and rolling back Rex recipes."""

    def __init__(
        self,
        store: WorkspaceRecipeStore,
        *,
        receipt_store: OwnedPlacementReceiptStore | None = None,
        receipt_dir: Path | str | None = None,
        server: str | None = None,
        rex_bin: str = "rex",
        client_id: str | None = None,
        layer_client: RexLayerClient | None = None,
        ops_caller: RexClientApiCaller | None = None,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
        environ: Mapping[str, str] | None = None,
        server_id: str | None = None,
        local_host_id: str | None = None,
    ) -> None:
        self.store = store
        if receipt_store is not None:
            self.receipt_store = receipt_store
        elif receipt_dir is not None:
            self.receipt_store = OwnedPlacementReceiptStore(receipt_dir)
        else:
            self.receipt_store = OwnedPlacementReceiptStore(store.path.parent / "receipts")

        self._raw_server = server
        self._rex_bin = rex_bin
        self._client_id = client_id
        self._ops_caller = ops_caller
        self._timeout_seconds = float(timeout_seconds)
        self._environ = dict(environ) if environ is not None else None
        self._explicit_server_id = server_id
        self._local_host_id = local_host_id
        self._provided_layer_client = layer_client
        self._layer_client: RexLayerClient | None = layer_client

    def _check_remote_endpoint_guard(self, *, stage: str = "remote_guard") -> str | None:
        """Refuse any non-local Rex server endpoint before making any RPC."""
        if self._raw_server is not None:
            return _validate_local_server_endpoint(self._raw_server, stage=stage)
        env = os.environ if self._environ is None else self._environ
        ambient = env.get("REX_SERVER")
        if isinstance(ambient, str) and ambient.strip():
            return _validate_local_server_endpoint(ambient.strip(), stage=stage)
        return None

    def _get_layer_client(self) -> RexLayerClient:
        validated_server = self._check_remote_endpoint_guard()
        if self._layer_client is None:
            self._layer_client = RexLayerClient(
                server=validated_server,
                rex_bin=self._rex_bin,
                timeout_seconds=self._timeout_seconds,
                environ=self._environ,
            )
        return self._layer_client

    def _effective_ops_caller(self) -> RexClientApiCaller | None:
        if self._ops_caller is not None:
            return self._ops_caller
        if self._provided_layer_client is not None and self._raw_server is None:
            layer_client = self._provided_layer_client

            def _bridged(method: str, params: Mapping[str, Any] | None) -> Mapping[str, Any]:
                sid = None
                if isinstance(params, Mapping):
                    raw_sid = params.get("session_id")
                    if isinstance(raw_sid, str) and raw_sid.startswith("session:"):
                        sid = raw_sid
                return layer_client.call(method, params, session_id=sid)

            return _bridged

        validated_server = self._check_remote_endpoint_guard()
        if self._rex_bin == "rex" and validated_server is None and self._client_id is None:
            return None

        def _cli_caller(method: str, params: Mapping[str, Any] | None) -> Mapping[str, Any]:
            sid = None
            if isinstance(params, Mapping):
                raw_sid = params.get("session_id")
                if isinstance(raw_sid, str) and raw_sid.startswith("session:"):
                    sid = raw_sid
            return call_rex_api(
                method,
                params,
                server=validated_server,
                client=self._client_id,
                session=sid,
                timeout=self._timeout_seconds,
                rex_bin=self._rex_bin,
            )

        return _cli_caller

    def inspect_server(self) -> ServerIdentity:
        """Inspect the connected Rex server and refuse remote servers (observational only)."""
        validated_server = self._check_remote_endpoint_guard(stage="inspect_server")
        client = self._get_layer_client()

        status_doc: dict[str, Any] | None = None
        try:
            raw_status = client.call("server.status", None)
            if isinstance(raw_status, Mapping):
                status_doc = dict(raw_status)
        except (RexLayerError, RexClientError):
            status_doc = None

        version = client.server_version(refresh=True)
        api_revision = version.api_revision

        host_id: str | None = None
        instance_id: str | None = None
        transport = "unix"
        is_remote = False

        if status_doc is not None:
            if status_doc.get("is_remote") is True:
                is_remote = True
            raw_host = status_doc.get("host_id")
            if isinstance(raw_host, str) and raw_host:
                host_id = raw_host
            raw_instance = status_doc.get("instance_id")
            if isinstance(raw_instance, str) and raw_instance:
                instance_id = raw_instance
            raw_listeners = status_doc.get("listeners")
            if isinstance(raw_listeners, list) and raw_listeners:
                primary = next(
                    (
                        item
                        for item in raw_listeners
                        if isinstance(item, Mapping) and item.get("primary") is True
                    ),
                    raw_listeners[0] if isinstance(raw_listeners[0], Mapping) else None,
                )
                if isinstance(primary, Mapping):
                    raw_transport = primary.get("transport")
                    if isinstance(raw_transport, str) and raw_transport:
                        transport = raw_transport
                        if transport not in _LOCAL_TRANSPORTS:
                            is_remote = True
                    raw_ep = primary.get("endpoint")
                    if isinstance(raw_ep, str) and _REMOTE_SCHEME_RE.match(raw_ep):
                        is_remote = True
            if (
                self._local_host_id is not None
                and host_id is not None
                and host_id != self._local_host_id
            ):
                is_remote = True

        if is_remote:
            raise RemoteRecipeRefusedError(
                f"Connected Rex server uses remote transport {transport!r} or foreign host_id "
                f"{host_id!r}; remote workspace recipes are reserved for v0.0.7 (SUB-450).",
                server=validated_server,
                stage="inspect_server",
            )

        derived_server_id = (
            self._explicit_server_id
            or (
                status_doc.get("server_id")
                if status_doc is not None and isinstance(status_doc.get("server_id"), str)
                else None
            )
            or instance_id
            or host_id
            or validated_server
            or "local-rex"
        )
        supports_floating = api_revision >= FLOATING_LAYERS_API_REVISION
        return ServerIdentity(
            server_id=derived_server_id,
            host_id=host_id,
            instance_id=instance_id,
            api_revision=api_revision,
            is_remote=False,
            transport=transport,
            supports_floating_layers=supports_floating,
            supports_detach_block=supports_floating,
            supports_focus_history=supports_floating,
        )

    def _verify_project_and_server(
        self,
        recipe: WorkspaceRecipe,
        *,
        project_id: str,
    ) -> ServerIdentity:
        clean_project = _validate_semantic_id(
            project_id, "project_id", reject_ephemeral_position=False
        )
        server_info = self.inspect_server()
        if clean_project != recipe.project_id:
            raise ProjectMismatchError(recipe.project_id, clean_project)
        if server_info.server_id != recipe.expected_server_id:
            raise ServerMismatchError(recipe.expected_server_id, server_info.server_id)
        return server_info

    def _resolve_session_id(
        self,
        recipe: WorkspaceRecipe,
        *,
        session_id: str | None = None,
    ) -> str:
        client = self._get_layer_client()
        query = session_id if session_id is not None else recipe.session_label
        resolved = client.resolve_one_target(TargetKind.SESSION, query)
        if not resolved.session_id:
            raise RexTargetNotFoundError(
                query,
                kinds=[TargetKind.SESSION.value],
                reason="target.resolve returned session without session_id",
            )
        return resolved.session_id

    def _resolve_panel_block(
        self,
        session_id: str,
        panel: RecipePanelSpec,
        blocks_by_id: Mapping[str, BlockInfo],
        blocks_by_label: Mapping[str, list[BlockInfo]],
        receipt_entry: OwnedPanelEntry | None,
        *,
        expected_block_id: str | None = None,
        server_host_id: str | None = None,
    ) -> tuple[BlockInfo | None, RecoveryOutcome | None]:
        """Resolve one panel's live block via ``target.resolve`` + ``list_blocks``, verifying safety."""
        client = self._get_layer_client()
        entries = client.resolve_targets(
            TargetKind.BLOCK,
            [panel.label],
            scope={"session": session_id},
        )
        entry = entries[0]
        if entry.status == "ambiguous":
            raise RexTargetAmbiguousError(
                panel.label,
                kinds=[TargetKind.BLOCK.value],
                candidates=entry.candidates,
                reason=entry.reason or "Multiple blocks share recipe panel label.",
            )

        label_matches = blocks_by_label.get(panel.label, [])
        if len(label_matches) > 1:
            raise RexTargetAmbiguousError(
                panel.label,
                kinds=[TargetKind.BLOCK.value],
                reason=f"{len(label_matches)} live blocks share label {panel.label!r}.",
            )

        matched: BlockInfo | None = None
        recovery: RecoveryOutcome | None = None

        if entry.status == "resolved" and entry.target is not None and entry.target.block_id:
            matched = blocks_by_id.get(entry.target.block_id)
        elif len(label_matches) == 1:
            matched = label_matches[0]

        if matched is None and receipt_entry is not None:
            by_receipt = blocks_by_id.get(receipt_entry.block_id)
            if by_receipt is not None:
                matched = by_receipt
            else:
                recovery = RecoveryOutcome(
                    kind=RecoveryKind.DELETED_BLOCK,
                    panel_id=panel.panel_id,
                    block_id=receipt_entry.block_id,
                    detail=(
                        f"Previously owned block {receipt_entry.block_id!r} for panel "
                        f"{panel.panel_id!r} no longer exists; will recreate cleanly."
                    ),
                )

        if matched is not None:
            if expected_block_id is not None and matched.block_id != expected_block_id:
                raise BlockIdentityMismatchError(
                    expected_block_id=expected_block_id,
                    actual_block_id=matched.block_id,
                    panel_id=panel.panel_id,
                )
            if matched.creator_name is not None and matched.creator_name != panel.expected_creator:
                raise CreatorMismatchError(
                    block_id=matched.block_id,
                    expected_creator=panel.expected_creator,
                    actual_creator=matched.creator_name,
                )
            if (
                server_host_id is not None
                and matched.host_id is not None
                and matched.host_id != server_host_id
            ):
                raise RemoteRecipeRefusedError(
                    f"Block {matched.block_id!r} runs on remote host_id {matched.host_id!r} "
                    f"(local host_id={server_host_id!r}); remote recipes are reserved for v0.0.7 (SUB-450).",
                    stage="verify_block_host",
                )
        elif expected_block_id is not None:
            raise BlockIdentityMismatchError(
                expected_block_id=expected_block_id,
                actual_block_id="<missing>",
                panel_id=panel.panel_id,
            )

        return matched, recovery

    def _is_foreign_owner(
        self,
        block: BlockInfo,
        receipt: OwnedPlacementReceipt | None,
        receipt_entry: OwnedPanelEntry | None,
    ) -> bool:
        if block.owner is None:
            return False
        known_ours: set[str] = set()
        if self._client_id is not None:
            known_ours.add(self._client_id)
        if receipt is not None and receipt.client_id is not None:
            known_ours.add(receipt.client_id)
        if receipt_entry is not None and receipt_entry.owner_client_id is not None:
            known_ours.add(receipt_entry.owner_client_id)
        return bool(known_ours) and block.owner not in known_ours

    def _effective_panel_bounds(
        self,
        panel: RecipePanelSpec,
        display: DisplayGeometry | None,
    ) -> tuple[Bounds | None, bool]:
        if panel.bounds is None:
            return None, False
        if display is None:
            return panel.bounds, False
        fitted = display.fit_bounds(panel.bounds)
        return fitted, not _bounds_close(fitted, panel.bounds)

    def _check_source_available(
        self,
        panel: RecipePanelSpec,
        source_exists: Callable[[str], bool] | None,
    ) -> bool:
        if panel.source_ref is None:
            return True
        if source_exists is not None:
            return bool(source_exists(panel.source_ref))
        if panel.source_ref.startswith("/"):
            return Path(panel.source_ref).exists()
        return True

    def _selection_bindings_from_receipt(
        self,
        receipt: OwnedPlacementReceipt | None,
    ) -> dict[str, dict[str, str | None]] | None:
        if receipt is None:
            return None
        return {
            entry.panel_id: {"block_id": entry.block_id, "layer_id": entry.layer_id}
            for entry in receipt.owned_panels
        }

    def export_selection_view(
        self,
        recipe_name: str,
        *,
        surface: str | None = None,
        selected_case_id: str | None = None,
    ) -> WorkspaceSelectionView:
        """Export registered semantic selection projection for Manager, TUI, and Mac app."""
        recipe = self.store.require(recipe_name)
        receipt = self.receipt_store.load(recipe.recipe_id)
        return recipe.export_selection_view(
            surface=surface,
            selected_case_id=selected_case_id,
            panel_bindings=self._selection_bindings_from_receipt(receipt),
        )

    def preview_recipe(
        self,
        recipe_name: str,
        *,
        project_id: str,
        session_id: str | None = None,
        anchor_block_id: str | None = None,
        display: DisplayGeometry | None = None,
        expected_block_ids: Mapping[str, str] | None = None,
        source_exists: Callable[[str], bool] | None = None,
        legacy_floating_fallback: LegacyFloatingFallback | str = LegacyFloatingFallback.TILED,
    ) -> RecipePreview:
        """Strictly observational preview (zero Rex mutations) of applying a named recipe."""
        fallback_policy = (
            legacy_floating_fallback
            if isinstance(legacy_floating_fallback, LegacyFloatingFallback)
            else LegacyFloatingFallback(legacy_floating_fallback)
        )
        recipe = self.store.require(recipe_name)
        server_info = self._verify_project_and_server(recipe, project_id=project_id)
        resolved_session_id = self._resolve_session_id(recipe, session_id=session_id)

        client = self._get_layer_client()
        live_blocks = client.list_blocks(resolved_session_id)
        live_view = client.session_view(resolved_session_id)
        receipt = self.receipt_store.load(recipe.recipe_id)

        blocks_by_id = {block.block_id: block for block in live_blocks}
        blocks_by_label: dict[str, list[BlockInfo]] = {}
        for block in live_blocks:
            if block.label:
                blocks_by_label.setdefault(block.label, []).append(block)
        floating_layers = _extract_floating_layers(live_view)

        recoveries: list[RecoveryOutcome] = []
        warnings: list[str] = []
        planned: list[PlannedPanelAction] = []

        if (
            receipt is not None
            and self._client_id is not None
            and receipt.client_id is not None
            and receipt.client_id != self._client_id
        ):
            recoveries.append(
                RecoveryOutcome(
                    kind=RecoveryKind.REPLACED_CLIENT,
                    detail=(
                        f"Rex client changed from {receipt.client_id!r} to {self._client_id!r}; "
                        "will re-claim owned panels non-intrusively via session.own_block(mode='request')."
                    ),
                    previous_client_id=receipt.client_id,
                    current_client_id=self._client_id,
                )
            )

        display_fp = display.fingerprint() if display is not None else None
        display_changed = (
            display_fp is not None
            and receipt is not None
            and receipt.display_fingerprint is not None
            and receipt.display_fingerprint != display_fp
        )
        if display_changed:
            recoveries.append(
                RecoveryOutcome(
                    kind=RecoveryKind.DISPLAY_CHANGED,
                    detail=(
                        f"Display geometry changed ({receipt.display_fingerprint} -> {display_fp}); "
                        "existing floating panels will be resized to fit."
                    ),
                )
            )

        if recipe.disabled:
            warnings.append(f"Recipe {recipe.name!r} is disabled; apply_recipe will make no changes.")
            for panel in recipe.panels:
                planned.append(
                    PlannedPanelAction(
                        panel_id=panel.panel_id,
                        label=panel.label,
                        requested_placement=panel.placement,
                        effective_placement=panel.placement.value,
                        action=PanelActionKind.SKIP_DISABLED,
                    )
                )
            return RecipePreview(
                recipe_id=recipe.recipe_id,
                recipe_name=recipe.name,
                recipe_revision=recipe.revision,
                project_id=recipe.project_id,
                server_id=server_info.server_id,
                session_id=resolved_session_id,
                session_label=recipe.session_label,
                api_revision=server_info.api_revision,
                disabled=True,
                actions=tuple(planned),
                recovery_outcomes=tuple(recoveries),
                warnings=tuple(warnings),
                selection_view=recipe.export_selection_view(
                    panel_bindings=self._selection_bindings_from_receipt(receipt)
                ),
                mutating_calls=0,
            )

        effective_anchor = (
            anchor_block_id
            or _extract_focused_block(live_view)
            or next(iter(_extract_placed_block_ids(live_view)), None)
        )

        for panel in recipe.panels:
            receipt_entry = receipt.panel_by_id(panel.panel_id) if receipt is not None else None
            expected_bid = (
                expected_block_ids.get(panel.panel_id) if expected_block_ids is not None else None
            )
            matched, block_recovery = self._resolve_panel_block(
                resolved_session_id,
                panel,
                blocks_by_id,
                blocks_by_label,
                receipt_entry,
                expected_block_id=expected_bid,
                server_host_id=server_info.host_id,
            )
            if block_recovery is not None:
                recoveries.append(block_recovery)

            target_bounds, clamped = self._effective_panel_bounds(panel, display)
            if clamped:
                recoveries.append(
                    RecoveryOutcome(
                        kind=RecoveryKind.DISPLAY_CHANGED,
                        panel_id=panel.panel_id,
                        detail=f"Clamped panel {panel.panel_id!r} bounds to fit display safe area.",
                    )
                )

            if not self._check_source_available(panel, source_exists):
                rec = RecoveryOutcome(
                    kind=RecoveryKind.DELETED_SOURCE,
                    panel_id=panel.panel_id,
                    source_ref=panel.source_ref,
                    detail=f"Panel {panel.panel_id!r} source {panel.source_ref!r} was deleted; skipping creation.",
                )
                recoveries.append(rec)
                warnings.append(rec.detail)
                planned.append(
                    PlannedPanelAction(
                        panel_id=panel.panel_id,
                        label=panel.label,
                        requested_placement=panel.placement,
                        effective_placement="skipped",
                        action=PanelActionKind.SKIP_DELETED_SOURCE,
                        existing_block_id=matched.block_id if matched is not None else None,
                        recovery_note=rec.detail,
                    )
                )
                continue

            if matched is not None:
                if matched.is_detached:
                    if (
                        panel.placement is PanelPlacement.FLOATING
                        and not server_info.supports_floating_layers
                    ):
                        reason = (
                            f"Rex API {server_info.api_revision} < {FLOATING_LAYERS_API_REVISION}; "
                            "cannot re-float detached block natively."
                        )
                        recoveries.append(
                            RecoveryOutcome(
                                kind=RecoveryKind.CAPABILITY_FALLBACK,
                                panel_id=panel.panel_id,
                                block_id=matched.block_id,
                                detail=reason,
                            )
                        )
                        planned.append(
                            PlannedPanelAction(
                                panel_id=panel.panel_id,
                                label=panel.label,
                                requested_placement=panel.placement,
                                effective_placement="tiled_fallback",
                                action=PanelActionKind.RESUME_DETACHED,
                                existing_block_id=matched.block_id,
                                target_bounds=target_bounds,
                                capability_fallback=True,
                                fallback_reason=reason,
                            )
                        )
                    else:
                        planned.append(
                            PlannedPanelAction(
                                panel_id=panel.panel_id,
                                label=panel.label,
                                requested_placement=panel.placement,
                                effective_placement=panel.placement.value,
                                action=PanelActionKind.RESUME_DETACHED,
                                existing_block_id=matched.block_id,
                                target_bounds=target_bounds,
                            )
                        )
                    continue

                # Already placed block!
                layer_info = floating_layers.get(matched.layer_id) if matched.layer_id else None
                if panel.placement is PanelPlacement.FLOATING:
                    if layer_info is not None:
                        layer_state = layer_info.get("state", "normal")
                        cur_bounds = _layer_bounds(layer_info)
                        if layer_state == LayerState.MINIMIZED.value:
                            action_kind = PanelActionKind.RESTORE_MINIMIZED
                        elif (
                            target_bounds is not None
                            and (display_changed or not _bounds_close(cur_bounds, target_bounds))
                        ):
                            action_kind = PanelActionKind.RESIZE
                        else:
                            action_kind = PanelActionKind.REUSE
                        planned.append(
                            PlannedPanelAction(
                                panel_id=panel.panel_id,
                                label=panel.label,
                                requested_placement=panel.placement,
                                effective_placement=PanelPlacement.FLOATING.value,
                                action=action_kind,
                                existing_block_id=matched.block_id,
                                existing_layer_id=matched.layer_id,
                                target_bounds=target_bounds,
                            )
                        )
                    elif server_info.supports_floating_layers:
                        planned.append(
                            PlannedPanelAction(
                                panel_id=panel.panel_id,
                                label=panel.label,
                                requested_placement=panel.placement,
                                effective_placement=PanelPlacement.FLOATING.value,
                                action=PanelActionKind.FLOAT_EXISTING,
                                existing_block_id=matched.block_id,
                                target_bounds=target_bounds,
                            )
                        )
                    else:
                        reason = (
                            f"Rex API {server_info.api_revision} < {FLOATING_LAYERS_API_REVISION}; "
                            "keeping existing tiled block."
                        )
                        planned.append(
                            PlannedPanelAction(
                                panel_id=panel.panel_id,
                                label=panel.label,
                                requested_placement=panel.placement,
                                effective_placement="tiled_fallback",
                                action=PanelActionKind.REUSE,
                                existing_block_id=matched.block_id,
                                capability_fallback=True,
                                fallback_reason=reason,
                            )
                        )
                else:
                    planned.append(
                        PlannedPanelAction(
                            panel_id=panel.panel_id,
                            label=panel.label,
                            requested_placement=panel.placement,
                            effective_placement=panel.placement.value,
                            action=PanelActionKind.REUSE,
                            existing_block_id=matched.block_id,
                            existing_layer_id=matched.layer_id,
                        )
                    )
                continue

            # Absent -> plan create (with API < 37 floating fallback if needed)
            if (
                panel.placement is PanelPlacement.FLOATING
                and not server_info.supports_floating_layers
            ):
                reason = (
                    f"Rex server API revision {server_info.api_revision} does not support "
                    f"floating layers (requires >= {FLOATING_LAYERS_API_REVISION})."
                )
                recoveries.append(
                    RecoveryOutcome(
                        kind=RecoveryKind.CAPABILITY_FALLBACK,
                        panel_id=panel.panel_id,
                        detail=reason,
                    )
                )
                use_tiled = (
                    fallback_policy is LegacyFloatingFallback.TILED
                    and effective_anchor is not None
                )
                planned.append(
                    PlannedPanelAction(
                        panel_id=panel.panel_id,
                        label=panel.label,
                        requested_placement=panel.placement,
                        effective_placement="tiled_fallback" if use_tiled else "text_fallback",
                        action=(
                            PanelActionKind.FALLBACK_TILED
                            if use_tiled
                            else PanelActionKind.FALLBACK_TEXT
                        ),
                        target_bounds=target_bounds,
                        capability_fallback=True,
                        fallback_reason=reason,
                    )
                )
            else:
                planned.append(
                    PlannedPanelAction(
                        panel_id=panel.panel_id,
                        label=panel.label,
                        requested_placement=panel.placement,
                        effective_placement=panel.placement.value,
                        action=PanelActionKind.CREATE,
                        target_bounds=target_bounds,
                    )
                )

        return RecipePreview(
            recipe_id=recipe.recipe_id,
            recipe_name=recipe.name,
            recipe_revision=recipe.revision,
            project_id=recipe.project_id,
            server_id=server_info.server_id,
            session_id=resolved_session_id,
            session_label=recipe.session_label,
            api_revision=server_info.api_revision,
            disabled=False,
            actions=tuple(planned),
            recovery_outcomes=tuple(recoveries),
            warnings=tuple(warnings),
            selection_view=recipe.export_selection_view(
                panel_bindings=self._selection_bindings_from_receipt(receipt)
            ),
            mutating_calls=0,
        )

    def _claim_non_intrusive_ownership(
        self,
        session_id: str,
        block_id: str,
    ) -> str | None:
        """Claim a recipe-owned block non-intrusively via ``session.own_block(mode='request')``."""
        try:
            reply = request_block_ownership(
                session_id,
                [block_id],
                take=False,
                server=self._check_remote_endpoint_guard(stage="session.own_block"),
                client=self._client_id,
                caller=self._effective_ops_caller(),
                timeout=self._timeout_seconds,
            )
        except (RexClientError, RexLayerError):
            return self._client_id
        for item in reply.get("blocks", []):
            if isinstance(item, Mapping) and item.get("block_id") == block_id:
                owner = item.get("owner")
                if isinstance(owner, str) and owner:
                    return owner
        return self._client_id

    def _create_split_panel(
        self,
        session_id: str,
        panel: RecipePanelSpec,
        anchor_block_id: str,
        *,
        idempotency_key: str,
    ) -> tuple[str, str | None]:
        client = self._get_layer_client()
        layout = build_terminal_block_layout(
            command=panel.command,
            label=panel.label,
            cwd=panel.cwd,
            env=panel.env_dict(),
            keep_open=panel.keep_open,
        )
        payload: dict[str, Any] = {
            "session_id": session_id,
            "anchor_id": anchor_block_id,
            "direction": panel.split_direction.value,
            "side": panel.split_side.value,
            "focus": False,
            "layout": layout,
            "idempotency_key": idempotency_key,
        }
        if panel.split_ratio is not None:
            payload["ratio"] = panel.split_ratio
        reply = client.call("session.new_split", payload, session_id=session_id)
        block_ids = reply.get("block_ids")
        if not isinstance(block_ids, list) or not block_ids or not isinstance(block_ids[0], str):
            raise WorkspaceRecipeError(
                "invalid_response",
                "session.new_split",
                "session.new_split response missing created block_ids.",
            )
        block_id = block_ids[0]
        return block_id, None

    def _create_tab_panel(
        self,
        session_id: str,
        panel: RecipePanelSpec,
        *,
        idempotency_key: str,
    ) -> tuple[str, str | None]:
        client = self._get_layer_client()
        layout = build_terminal_block_layout(
            command=panel.command,
            label=panel.label,
            cwd=panel.cwd,
            env=panel.env_dict(),
            keep_open=panel.keep_open,
        )
        payload: dict[str, Any] = {
            "session_id": session_id,
            "window_label": panel.label,
            "focus": False,
            "layout": layout,
            "idempotency_key": idempotency_key,
        }
        reply = client.call("session.new_window", payload, session_id=session_id)
        block_ids = reply.get("block_ids")
        if not isinstance(block_ids, list) or not block_ids or not isinstance(block_ids[0], str):
            raise WorkspaceRecipeError(
                "invalid_response",
                "session.new_window",
                "session.new_window response missing created block_ids.",
            )
        window_id = reply.get("window_id") if isinstance(reply.get("window_id"), str) else None
        return block_ids[0], window_id

    def apply_recipe(
        self,
        recipe_name: str,
        *,
        project_id: str,
        session_id: str | None = None,
        anchor_block_id: str | None = None,
        display: DisplayGeometry | None = None,
        expected_block_ids: Mapping[str, str] | None = None,
        source_exists: Callable[[str], bool] | None = None,
        fallback_cards: Mapping[str, ComparisonCard | QuestionCard] | None = None,
        legacy_floating_fallback: LegacyFloatingFallback | str = LegacyFloatingFallback.TILED,
    ) -> RecipeApplyResult:
        """Idempotently apply or resume a named local Rex workspace recipe without stealing focus."""
        fallback_policy = (
            legacy_floating_fallback
            if isinstance(legacy_floating_fallback, LegacyFloatingFallback)
            else LegacyFloatingFallback(legacy_floating_fallback)
        )
        recipe = self.store.require(recipe_name)
        server_info = self._verify_project_and_server(recipe, project_id=project_id)
        resolved_session_id = self._resolve_session_id(recipe, session_id=session_id)

        client = self._get_layer_client()
        live_blocks = client.list_blocks(resolved_session_id)
        live_view = client.session_view(resolved_session_id)
        receipt = self.receipt_store.load(recipe.recipe_id)
        prior_focused = _extract_focused_block(live_view)

        if recipe.disabled:
            skipped = tuple(
                AppliedPanelOutcome(
                    panel_id=panel.panel_id,
                    label=panel.label,
                    action=PanelActionKind.SKIP_DISABLED,
                    effective_placement=panel.placement.value,
                )
                for panel in recipe.panels
            )
            return RecipeApplyResult(
                recipe_id=recipe.recipe_id,
                recipe_name=recipe.name,
                recipe_revision=recipe.revision,
                project_id=recipe.project_id,
                server_id=server_info.server_id,
                session_id=resolved_session_id,
                status="disabled",
                panels=skipped,
                receipt=receipt,
                recovery_outcomes=(),
                prior_focused_block_id=prior_focused,
                selection_view=recipe.export_selection_view(
                    panel_bindings=self._selection_bindings_from_receipt(receipt)
                ),
            )

        blocks_by_id = {block.block_id: block for block in live_blocks}
        blocks_by_label: dict[str, list[BlockInfo]] = {}
        for block in live_blocks:
            if block.label:
                blocks_by_label.setdefault(block.label, []).append(block)
        floating_layers = _extract_floating_layers(live_view)

        recoveries: list[RecoveryOutcome] = []
        if (
            receipt is not None
            and self._client_id is not None
            and receipt.client_id is not None
            and receipt.client_id != self._client_id
        ):
            recoveries.append(
                RecoveryOutcome(
                    kind=RecoveryKind.REPLACED_CLIENT,
                    detail=(
                        f"Rex client changed from {receipt.client_id!r} to {self._client_id!r}; "
                        "re-claiming owned panels with session.own_block(mode='request')."
                    ),
                    previous_client_id=receipt.client_id,
                    current_client_id=self._client_id,
                )
            )

        display_fp = display.fingerprint() if display is not None else None
        display_changed = (
            display_fp is not None
            and receipt is not None
            and receipt.display_fingerprint is not None
            and receipt.display_fingerprint != display_fp
        )
        if display_changed:
            recoveries.append(
                RecoveryOutcome(
                    kind=RecoveryKind.DISPLAY_CHANGED,
                    detail=f"Display geometry changed ({receipt.display_fingerprint} -> {display_fp}).",
                )
            )

        effective_anchor = (
            anchor_block_id
            or prior_focused
            or next(iter(_extract_placed_block_ids(live_view)), None)
        )

        # Pre-mutation verification pass: resolve ALL panel labels & check creators/hosts/IDs
        # before mutating anything so a single bad panel never leaves partial changes.
        prechecked: list[tuple[RecipePanelSpec, BlockInfo | None, RecoveryOutcome | None, Bounds | None]] = []
        for panel in recipe.panels:
            receipt_entry = receipt.panel_by_id(panel.panel_id) if receipt is not None else None
            expected_bid = (
                expected_block_ids.get(panel.panel_id) if expected_block_ids is not None else None
            )
            matched, block_recovery = self._resolve_panel_block(
                resolved_session_id,
                panel,
                blocks_by_id,
                blocks_by_label,
                receipt_entry,
                expected_block_id=expected_bid,
                server_host_id=server_info.host_id,
            )
            target_bounds, clamped = self._effective_panel_bounds(panel, display)
            if clamped:
                recoveries.append(
                    RecoveryOutcome(
                        kind=RecoveryKind.DISPLAY_CHANGED,
                        panel_id=panel.panel_id,
                        detail=f"Clamped panel {panel.panel_id!r} bounds to display safe area.",
                    )
                )
            prechecked.append((panel, matched, block_recovery, target_bounds))

        outcomes: list[AppliedPanelOutcome] = []
        owned_entries: list[OwnedPanelEntry] = []

        for panel, matched, block_recovery, target_bounds in prechecked:
            if block_recovery is not None:
                recoveries.append(block_recovery)

            if not self._check_source_available(panel, source_exists):
                recoveries.append(
                    RecoveryOutcome(
                        kind=RecoveryKind.DELETED_SOURCE,
                        panel_id=panel.panel_id,
                        source_ref=panel.source_ref,
                        detail=f"Panel {panel.panel_id!r} source {panel.source_ref!r} was deleted.",
                    )
                )
                outcomes.append(
                    AppliedPanelOutcome(
                        panel_id=panel.panel_id,
                        label=panel.label,
                        action=PanelActionKind.SKIP_DELETED_SOURCE,
                        effective_placement="skipped",
                        block_id=matched.block_id if matched is not None else None,
                    )
                )
                continue

            receipt_entry = receipt.panel_by_id(panel.panel_id) if receipt is not None else None

            # Case 1: Matching live block exists!
            if matched is not None:
                if self._is_foreign_owner(matched, receipt, receipt_entry):
                    recoveries.append(
                        RecoveryOutcome(
                            kind=RecoveryKind.OWNED_BY_OTHER_CLIENT,
                            panel_id=panel.panel_id,
                            block_id=matched.block_id,
                            previous_client_id=matched.owner,
                            current_client_id=self._client_id,
                            detail=(
                                f"Block {matched.block_id!r} is owned by another client "
                                f"({matched.owner!r}); reusing without taking ownership."
                            ),
                        )
                    )
                    outcomes.append(
                        AppliedPanelOutcome(
                            panel_id=panel.panel_id,
                            label=panel.label,
                            action=PanelActionKind.REUSE,
                            effective_placement=panel.placement.value,
                            block_id=matched.block_id,
                            layer_id=matched.layer_id,
                            window_id=matched.window_id,
                            bounds=target_bounds,
                            owner_client_id=matched.owner,
                        )
                    )
                    continue

                # Case 1A: Detached block -> re-place cleanly without spawning duplicate!
                if matched.is_detached:
                    if effective_anchor is None:
                        raise WorkspaceRecipeError(
                            "missing_anchor_block",
                            "apply_recipe",
                            f"Cannot reattach detached block {matched.block_id!r} without a placed anchor block.",
                        )
                    client.attach_detached_block(
                        resolved_session_id,
                        matched.block_id,
                        effective_anchor,
                        direction=panel.split_direction,
                        side=panel.split_side,
                        ratio=panel.split_ratio,
                        check_capability=False,
                    )
                    new_layer_id: str | None = None
                    cap_fallback = False
                    fallback_reason: str | None = None
                    effective_place = panel.placement.value
                    if panel.placement is PanelPlacement.FLOATING:
                        if server_info.supports_floating_layers:
                            assert target_bounds is not None
                            floated = client.float_existing_block(
                                resolved_session_id,
                                matched.block_id,
                                target_bounds,
                                check_capability=False,
                            )
                            new_layer_id = floated.layer_id
                        else:
                            cap_fallback = True
                            effective_place = "tiled_fallback"
                            fallback_reason = (
                                f"Rex API {server_info.api_revision} < {FLOATING_LAYERS_API_REVISION}; "
                                "reattached block as tiled split."
                            )
                            recoveries.append(
                                RecoveryOutcome(
                                    kind=RecoveryKind.CAPABILITY_FALLBACK,
                                    panel_id=panel.panel_id,
                                    block_id=matched.block_id,
                                    detail=fallback_reason,
                                )
                            )
                    owner_id = self._claim_non_intrusive_ownership(resolved_session_id, matched.block_id)
                    outcomes.append(
                        AppliedPanelOutcome(
                            panel_id=panel.panel_id,
                            label=panel.label,
                            action=PanelActionKind.RESUME_DETACHED,
                            effective_placement=effective_place,
                            block_id=matched.block_id,
                            layer_id=new_layer_id,
                            window_id=matched.window_id,
                            bounds=target_bounds,
                            owner_client_id=owner_id,
                            capability_fallback=cap_fallback,
                            fallback_reason=fallback_reason,
                        )
                    )
                    owned_entries.append(
                        OwnedPanelEntry(
                            panel_id=panel.panel_id,
                            label=panel.label,
                            block_id=matched.block_id,
                            placement=effective_place,
                            expected_creator=panel.expected_creator,
                            layer_id=new_layer_id,
                            window_id=matched.window_id,
                            owner_client_id=owner_id,
                            bounds=target_bounds,
                            evidence_identity=panel.evidence_identity,
                        )
                    )
                    continue

                # Case 1B: Already placed -> reuse, adjust bounds only if changed, never steal focus!
                layer_info = floating_layers.get(matched.layer_id) if matched.layer_id else None
                resulting_layer_id = matched.layer_id
                action_taken = PanelActionKind.REUSE
                effective_place = panel.placement.value
                cap_fallback = False
                fallback_reason = None

                if panel.placement is PanelPlacement.FLOATING:
                    if layer_info is not None and matched.layer_id is not None:
                        if layer_info.get("state") == LayerState.MINIMIZED.value:
                            client.set_floating_layer_state(
                                resolved_session_id,
                                matched.layer_id,
                                LayerState.NORMAL,
                                focus=False,
                                check_capability=False,
                            )
                            action_taken = PanelActionKind.RESTORE_MINIMIZED
                        cur_bounds = _layer_bounds(layer_info)
                        if (
                            target_bounds is not None
                            and (display_changed or not _bounds_close(cur_bounds, target_bounds))
                        ):
                            client.resize_floating_layer(
                                resolved_session_id,
                                matched.layer_id,
                                target_bounds,
                                check_capability=False,
                            )
                            action_taken = PanelActionKind.RESIZE
                    elif server_info.supports_floating_layers:
                        assert target_bounds is not None
                        floated = client.float_existing_block(
                            resolved_session_id,
                            matched.block_id,
                            target_bounds,
                            check_capability=False,
                        )
                        resulting_layer_id = floated.layer_id
                        action_taken = PanelActionKind.FLOAT_EXISTING
                    else:
                        cap_fallback = True
                        effective_place = "tiled_fallback"
                        fallback_reason = (
                            f"Rex API {server_info.api_revision} < {FLOATING_LAYERS_API_REVISION}; "
                            "reusing existing tiled block."
                        )

                owner_id = self._claim_non_intrusive_ownership(resolved_session_id, matched.block_id)
                outcomes.append(
                    AppliedPanelOutcome(
                        panel_id=panel.panel_id,
                        label=panel.label,
                        action=action_taken,
                        effective_placement=effective_place,
                        block_id=matched.block_id,
                        layer_id=resulting_layer_id,
                        window_id=matched.window_id,
                        bounds=target_bounds,
                        owner_client_id=owner_id,
                        capability_fallback=cap_fallback,
                        fallback_reason=fallback_reason,
                    )
                )
                owned_entries.append(
                    OwnedPanelEntry(
                        panel_id=panel.panel_id,
                        label=panel.label,
                        block_id=matched.block_id,
                        placement=effective_place,
                        expected_creator=panel.expected_creator,
                        layer_id=resulting_layer_id,
                        window_id=matched.window_id,
                        owner_client_id=owner_id,
                        bounds=target_bounds,
                        evidence_identity=panel.evidence_identity,
                    )
                )
                continue

            # Case 2: Absent -> create with deterministic idempotency_key and focus=False!
            recreate_tag = "recreate" if block_recovery is not None else "apply"
            op_id = f"recipe:{recipe.recipe_id}:rev{recipe.revision}:{panel.panel_id}:{recreate_tag}"

            if panel.placement is PanelPlacement.FLOATING:
                if server_info.supports_floating_layers:
                    assert target_bounds is not None
                    idem_key = compute_layer_idempotency_key(
                        op_id,
                        resolved_session_id,
                        panel.label,
                        bounds=target_bounds,
                        extra=(
                            {"evidence": panel.evidence_identity.canonical_key()}
                            if panel.evidence_identity is not None
                            else None
                        ),
                    )
                    opened = client.open_floating_layer(
                        resolved_session_id,
                        target_bounds,
                        command=panel.command,
                        label=panel.label,
                        cwd=panel.cwd,
                        env=panel.env_dict(),
                        keep_open=panel.keep_open,
                        focus=False,
                        idempotency_key=idem_key,
                        check_capability=False,
                    )
                    if not opened.block_ids:
                        raise WorkspaceRecipeError(
                            "empty_layer",
                            "session.new_layer",
                            f"session.new_layer returned no block_ids for panel {panel.panel_id!r}.",
                        )
                    block_id = opened.block_ids[0]
                    owner_id = self._claim_non_intrusive_ownership(resolved_session_id, block_id)
                    outcomes.append(
                        AppliedPanelOutcome(
                            panel_id=panel.panel_id,
                            label=panel.label,
                            action=PanelActionKind.CREATE,
                            effective_placement=PanelPlacement.FLOATING.value,
                            block_id=block_id,
                            layer_id=opened.layer_id,
                            bounds=target_bounds,
                            idempotency_key=opened.idempotency_key,
                            owner_client_id=owner_id,
                        )
                    )
                    owned_entries.append(
                        OwnedPanelEntry(
                            panel_id=panel.panel_id,
                            label=panel.label,
                            block_id=block_id,
                            placement=PanelPlacement.FLOATING.value,
                            expected_creator=panel.expected_creator,
                            layer_id=opened.layer_id,
                            owner_client_id=owner_id,
                            bounds=target_bounds,
                            evidence_identity=panel.evidence_identity,
                        )
                    )
                else:
                    # API < 37 capability fallback: tiled split or plain-text card!
                    reason = (
                        f"Rex server API revision {server_info.api_revision} does not support "
                        f"floating layers (requires >= {FLOATING_LAYERS_API_REVISION})."
                    )
                    recoveries.append(
                        RecoveryOutcome(
                            kind=RecoveryKind.CAPABILITY_FALLBACK,
                            panel_id=panel.panel_id,
                            detail=reason,
                        )
                    )
                    if (
                        fallback_policy is LegacyFloatingFallback.TILED
                        and effective_anchor is not None
                    ):
                        idem_key = make_rex_idempotency_key(
                            "session.new_split", op_id, resolved_session_id, panel.label
                        )
                        block_id, win_id = self._create_split_panel(
                            resolved_session_id,
                            panel,
                            effective_anchor,
                            idempotency_key=idem_key,
                        )
                        owner_id = self._claim_non_intrusive_ownership(resolved_session_id, block_id)
                        outcomes.append(
                            AppliedPanelOutcome(
                                panel_id=panel.panel_id,
                                label=panel.label,
                                action=PanelActionKind.FALLBACK_TILED,
                                effective_placement="tiled_fallback",
                                block_id=block_id,
                                window_id=win_id,
                                bounds=target_bounds,
                                idempotency_key=idem_key,
                                owner_client_id=owner_id,
                                capability_fallback=True,
                                fallback_reason=reason,
                            )
                        )
                        owned_entries.append(
                            OwnedPanelEntry(
                                panel_id=panel.panel_id,
                                label=panel.label,
                                block_id=block_id,
                                placement="tiled_fallback",
                                expected_creator=panel.expected_creator,
                                window_id=win_id,
                                owner_client_id=owner_id,
                                bounds=target_bounds,
                                evidence_identity=panel.evidence_identity,
                            )
                        )
                    else:
                        card = fallback_cards.get(panel.panel_id) if fallback_cards else None
                        fallback_text = _render_panel_fallback_text(panel, reason, card)
                        outcomes.append(
                            AppliedPanelOutcome(
                                panel_id=panel.panel_id,
                                label=panel.label,
                                action=PanelActionKind.FALLBACK_TEXT,
                                effective_placement="text_fallback",
                                bounds=target_bounds,
                                capability_fallback=True,
                                fallback_text=fallback_text,
                                fallback_reason=reason,
                            )
                        )
            elif panel.placement is PanelPlacement.SPLIT:
                if effective_anchor is None:
                    raise WorkspaceRecipeError(
                        "missing_anchor_block",
                        "apply_recipe",
                        f"Cannot create split panel {panel.panel_id!r} without an anchor block.",
                    )
                idem_key = make_rex_idempotency_key(
                    "session.new_split", op_id, resolved_session_id, panel.label
                )
                block_id, win_id = self._create_split_panel(
                    resolved_session_id,
                    panel,
                    effective_anchor,
                    idempotency_key=idem_key,
                )
                owner_id = self._claim_non_intrusive_ownership(resolved_session_id, block_id)
                outcomes.append(
                    AppliedPanelOutcome(
                        panel_id=panel.panel_id,
                        label=panel.label,
                        action=PanelActionKind.CREATE,
                        effective_placement=PanelPlacement.SPLIT.value,
                        block_id=block_id,
                        window_id=win_id,
                        idempotency_key=idem_key,
                        owner_client_id=owner_id,
                    )
                )
                owned_entries.append(
                    OwnedPanelEntry(
                        panel_id=panel.panel_id,
                        label=panel.label,
                        block_id=block_id,
                        placement=PanelPlacement.SPLIT.value,
                        expected_creator=panel.expected_creator,
                        window_id=win_id,
                        owner_client_id=owner_id,
                        evidence_identity=panel.evidence_identity,
                    )
                )
            else:
                # PanelPlacement.TAB
                idem_key = make_rex_idempotency_key(
                    "session.new_window", op_id, resolved_session_id, panel.label
                )
                block_id, win_id = self._create_tab_panel(
                    resolved_session_id,
                    panel,
                    idempotency_key=idem_key,
                )
                owner_id = self._claim_non_intrusive_ownership(resolved_session_id, block_id)
                outcomes.append(
                    AppliedPanelOutcome(
                        panel_id=panel.panel_id,
                        label=panel.label,
                        action=PanelActionKind.CREATE,
                        effective_placement=PanelPlacement.TAB.value,
                        block_id=block_id,
                        window_id=win_id,
                        idempotency_key=idem_key,
                        owner_client_id=owner_id,
                    )
                )
                owned_entries.append(
                    OwnedPanelEntry(
                        panel_id=panel.panel_id,
                        label=panel.label,
                        block_id=block_id,
                        placement=PanelPlacement.TAB.value,
                        expected_creator=panel.expected_creator,
                        window_id=win_id,
                        owner_client_id=owner_id,
                        evidence_identity=panel.evidence_identity,
                    )
                )

        # Preserve prior_focused_block_id from original receipt if it still exists and is not owned by us.
        owned_ids = {entry.block_id for entry in owned_entries}
        saved_prior_focus = prior_focused
        if (
            receipt is not None
            and receipt.prior_focused_block_id is not None
            and receipt.prior_focused_block_id not in owned_ids
            and receipt.prior_focused_block_id in blocks_by_id
        ):
            saved_prior_focus = receipt.prior_focused_block_id
        elif saved_prior_focus in owned_ids:
            saved_prior_focus = None

        new_receipt = self.receipt_store.save(
            OwnedPlacementReceipt(
                receipt_id=receipt.receipt_id if receipt is not None else f"rcpt-{uuid4().hex[:16]}",
                recipe_id=recipe.recipe_id,
                recipe_name=recipe.name,
                recipe_revision=recipe.revision,
                project_id=recipe.project_id,
                server_id=server_info.server_id,
                session_id=resolved_session_id,
                session_label=recipe.session_label,
                client_id=self._client_id,
                prior_focused_block_id=saved_prior_focus,
                display_fingerprint=display_fp,
                owned_panels=tuple(owned_entries),
            )
        )

        return RecipeApplyResult(
            recipe_id=recipe.recipe_id,
            recipe_name=recipe.name,
            recipe_revision=recipe.revision,
            project_id=recipe.project_id,
            server_id=server_info.server_id,
            session_id=resolved_session_id,
            status="applied",
            panels=tuple(outcomes),
            receipt=new_receipt,
            recovery_outcomes=tuple(recoveries),
            prior_focused_block_id=saved_prior_focus,
            selection_view=recipe.export_selection_view(
                panel_bindings=self._selection_bindings_from_receipt(new_receipt)
            ),
        )

    def rollback_owned(
        self,
        recipe_name: str,
        *,
        project_id: str,
        session_id: str | None = None,
        mode: RollbackMode | str = RollbackMode.CLOSE,
        return_focus: bool | None = None,
    ) -> RollbackResult:
        """Close or detach ONLY blocks/layers recorded in ``OwnedPlacementReceipt`` and restore focus."""
        rollback_mode = mode if isinstance(mode, RollbackMode) else RollbackMode(mode)
        recipe = self.store.require(recipe_name)
        server_info = self._verify_project_and_server(recipe, project_id=project_id)
        receipt = self.receipt_store.load(recipe.recipe_id)

        resolved_session_id = (
            session_id
            if session_id is not None
            else (
                receipt.session_id
                if receipt is not None
                else self._resolve_session_id(recipe)
            )
        )

        should_return_focus = (
            recipe.return_to_prior_editor if return_focus is None else bool(return_focus)
        )

        if receipt is None or not receipt.owned_panels:
            return RollbackResult(
                recipe_id=recipe.recipe_id,
                recipe_name=recipe.name,
                session_id=resolved_session_id,
                mode=rollback_mode,
                removed_block_ids=(),
                removed_layer_ids=(),
                skipped_foreign_block_ids=(),
                missing_block_ids=(),
                focus_reversed=False,
                focused_block_after=None,
                recovery_outcomes=(),
            )

        client = self._get_layer_client()
        live_blocks = client.list_blocks(resolved_session_id)
        live_view = client.session_view(resolved_session_id)
        blocks_by_id = {block.block_id: block for block in live_blocks}
        floating_layers = _extract_floating_layers(live_view)
        owned_block_ids = receipt.owned_block_ids()
        current_focused = _extract_focused_block(live_view)

        recoveries: list[RecoveryOutcome] = []
        removed_blocks: list[str] = []
        removed_layers: list[str] = []
        skipped_foreign: list[str] = []
        missing_blocks: list[str] = []
        retained_entries: list[OwnedPanelEntry] = []

        # Step 1: If focus is currently inside a recipe-owned block (or away from prior editor),
        # reverse focus history BEFORE closing owned blocks so focus cleanly lands back on the editor.
        focus_reversed = False
        if should_return_focus and server_info.supports_focus_history:
            focus_is_owned = current_focused in owned_block_ids
            focus_drifted = (
                receipt.prior_focused_block_id is not None
                and current_focused != receipt.prior_focused_block_id
            )
            if focus_is_owned or focus_drifted:
                try:
                    rev_reply = reverse_focus_history(
                        session_id=resolved_session_id,
                        server=self._check_remote_endpoint_guard(stage="focus_history.reverse"),
                        client=self._client_id,
                        caller=self._effective_ops_caller(),
                        timeout=self._timeout_seconds,
                    )
                    focus_reversed = bool(rev_reply.get("reversed", False))
                except (RexClientError, RexLayerError):
                    focus_reversed = False

        closed_layers: set[str] = set()
        validated_server = self._check_remote_endpoint_guard(stage="rollback_owned")
        ops_caller = self._effective_ops_caller()

        # Step 2: Close or detach ONLY receipted owned blocks/layers; NEVER touch foreign blocks.
        for entry in receipt.owned_panels:
            live = blocks_by_id.get(entry.block_id)
            if live is None:
                missing_blocks.append(entry.block_id)
                recoveries.append(
                    RecoveryOutcome(
                        kind=RecoveryKind.DELETED_BLOCK,
                        panel_id=entry.panel_id,
                        block_id=entry.block_id,
                        detail=f"Owned block {entry.block_id!r} was already closed before rollback.",
                    )
                )
                continue

            if live.creator_name is not None and live.creator_name != entry.expected_creator:
                raise CreatorMismatchError(
                    block_id=live.block_id,
                    expected_creator=entry.expected_creator,
                    actual_creator=live.creator_name,
                )

            if (
                server_info.host_id is not None
                and live.host_id is not None
                and live.host_id != server_info.host_id
            ):
                raise RemoteRecipeRefusedError(
                    f"Owned block {live.block_id!r} reports remote host_id {live.host_id!r}; "
                    "refusing rollback across remote host.",
                    stage="rollback_owned",
                )

            if self._is_foreign_owner(live, receipt, entry):
                skipped_foreign.append(live.block_id)
                recoveries.append(
                    RecoveryOutcome(
                        kind=RecoveryKind.OWNED_BY_OTHER_CLIENT,
                        panel_id=entry.panel_id,
                        block_id=live.block_id,
                        previous_client_id=live.owner,
                        current_client_id=self._client_id,
                        detail=(
                            f"Refusing to close/detach block {live.block_id!r} because it is now "
                            f"owned by another client ({live.owner!r})."
                        ),
                    )
                )
                continue

            with contextlib.suppress(RexClientError, RexLayerError):
                disown_blocks(
                    resolved_session_id,
                    [live.block_id],
                    server=validated_server,
                    client=self._client_id,
                    caller=ops_caller,
                    timeout=self._timeout_seconds,
                )

            if rollback_mode is RollbackMode.DETACH and server_info.supports_detach_block:
                if not live.is_detached:
                    client.detach_block(
                        resolved_session_id,
                        live.block_id,
                        check_capability=False,
                    )
                removed_blocks.append(live.block_id)
                retained_entries.append(replace(entry, layer_id=None))
                continue

            # RollbackMode.CLOSE
            live_layer_id = live.layer_id
            layer_doc = floating_layers.get(live_layer_id) if live_layer_id else None
            layer_only_ours = False
            if layer_doc is not None and live_layer_id is not None:
                layer_blocks = layer_doc.get("blocks")
                if isinstance(layer_blocks, list) and layer_blocks:
                    layer_bids = {
                        b.get("block_id")
                        for b in layer_blocks
                        if isinstance(b, Mapping) and isinstance(b.get("block_id"), str)
                    }
                    layer_only_ours = bool(layer_bids) and layer_bids.issubset(owned_block_ids)
                else:
                    layer_only_ours = True

            if (
                live_layer_id is not None
                and layer_only_ours
                and server_info.supports_floating_layers
            ):
                if live_layer_id not in closed_layers:
                    client.close_floating_layer(
                        resolved_session_id,
                        live_layer_id,
                        check_capability=False,
                    )
                    closed_layers.add(live_layer_id)
                    removed_layers.append(live_layer_id)
                removed_blocks.append(live.block_id)
            else:
                close_block_undoable(
                    resolved_session_id,
                    live.block_id,
                    undoable_for_secs=0,
                    keep_last=True,
                    server=validated_server,
                    client=self._client_id,
                    caller=ops_caller,
                    timeout=self._timeout_seconds,
                )
                removed_blocks.append(live.block_id)

        # Update or delete receipt cleanly.
        if rollback_mode is RollbackMode.DETACH and retained_entries:
            self.receipt_store.save(replace(receipt, owned_panels=tuple(retained_entries)))
        else:
            self.receipt_store.delete(recipe.recipe_id)

        # Observe post-rollback focus cleanly; if focus was still not reversed and drifted, try once more.
        view_after = client.session_view(resolved_session_id)
        focused_after = _extract_focused_block(view_after)
        if (
            should_return_focus
            and server_info.supports_focus_history
            and not focus_reversed
            and receipt.prior_focused_block_id is not None
            and focused_after != receipt.prior_focused_block_id
        ):
            try:
                rev_reply = reverse_focus_history(
                    session_id=resolved_session_id,
                    server=validated_server,
                    client=self._client_id,
                    caller=ops_caller,
                    timeout=self._timeout_seconds,
                )
                focus_reversed = bool(rev_reply.get("reversed", False))
                focused_after = _extract_focused_block(client.session_view(resolved_session_id))
            except (RexClientError, RexLayerError):
                pass

        return RollbackResult(
            recipe_id=recipe.recipe_id,
            recipe_name=recipe.name,
            session_id=resolved_session_id,
            mode=rollback_mode,
            removed_block_ids=tuple(removed_blocks),
            removed_layer_ids=tuple(removed_layers),
            skipped_foreign_block_ids=tuple(skipped_foreign),
            missing_block_ids=tuple(missing_blocks),
            focus_reversed=focus_reversed,
            focused_block_after=focused_after,
            recovery_outcomes=tuple(recoveries),
        )

    def disable_and_restore(
        self,
        recipe_name: str,
        *,
        project_id: str,
        session_id: str | None = None,
        mode: RollbackMode | str = RollbackMode.CLOSE,
    ) -> DisableRestoreResult:
        """Disable the recipe atomically, remove ONLY recipe-owned changes, and restore editor focus."""
        recipe = self.store.require(recipe_name)
        self._verify_project_and_server(recipe, project_id=project_id)
        rollback = self.rollback_owned(
            recipe.recipe_id,
            project_id=project_id,
            session_id=session_id,
            mode=mode,
            return_focus=True,
        )
        disabled_recipe = self.store.set_disabled(recipe.recipe_id, True)
        return DisableRestoreResult(recipe=disabled_recipe, rollback=rollback)
