"""Out-of-process supervised local/Rune app panel runner (`panel-surface.v1`).

Provides:
- Strict environment scrubbing (`build_scrubbed_panel_env`) so supervised `local_app`
  and `rune_app` children never inherit parent credentials or ambient secrets.
- `panel-surface.v1` out-of-process Unix domain socket control channel + `mmap` BGRA
  shared-memory double-buffered framebuffer (`PanelSurfaceChannel`).
- `SupervisedPanelManager` with durable `0o600` registry persistence, `SIDE_PANELS_LIVE_MAX`
  enforcement, trust-promotion refusal, exact target file SHA-256 invalidation, crash
  containment + clean restart, `panel_snapshot` PNG inspection via
  `scoped_root_reader.ScopedRootReader.describe_local_png`, and deterministic cleanup.
"""

from __future__ import annotations

import atexit
import errno
import fcntl
import hashlib
import hmac
import json
import math
import mmap
import os
import re
import secrets
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import IntFlag, auto
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal, Self

from . import panel_lease
from .limits import LIMITS
from .panel_card import Network, PanelCardRefused
from .panel_handoff import PANEL_SOCKET
from .panel_proposal import Launch, LaunchState, PanelPrograms, ProposalRefused, ProposedProgram
from .redact import redact
from .scoped_root_reader import (
    ReadOnlyRoot,
    ScopedReadError,
    ScopedRootReader,
)
from .script_sandbox import Surface

__all__ = [
    "PANEL_INPUT_EVENT_TYPES",
    "PANEL_KINDS",
    "PANEL_PLACEMENTS",
    "PANEL_SURFACE_FLAG_ACTIVE_BACK",
    "PANEL_SURFACE_FLAG_DOUBLE_BUFFERED",
    "PANEL_SURFACE_FLAG_READY",
    "PANEL_SURFACE_HEADER_STRUCT",
    "PANEL_SURFACE_MAGIC",
    "PANEL_SURFACE_PROTOCOL",
    "PANEL_VISIBILITIES",
    "RESTRICTED_TRUST_STATES",
    "SIDE_PANELS_LIVE_MAX",
    "TRUST_STATES",
    "PanelInputEventType",
    "PanelInvalidArgumentError",
    "PanelKind",
    "PanelLaunchError",
    "PanelLimitExceededError",
    "PanelMuxError",
    "PanelNotFoundError",
    "PanelPlacement",
    "PanelProtocolError",
    "PanelRecord",
    "PanelSurfaceChannel",
    "PanelSurfaceFlag",
    "PanelSurfaceFrame",
    "PanelTrustPromotionError",
    "PanelVisibility",
    "SupervisedPanelManager",
    "TrustState",
    "build_scrubbed_panel_env",
    "encode_bgra_to_png",
    "generate_panel_nonce",
    "is_sensitive_env_key",
    "read_panel_records",
    "read_shm_bgra_frame",
    "write_shm_bgra_frame",
]

PanelKind = Literal["glyph", "local_app", "rune_app", "terminal"]
PanelVisibility = Literal["visible", "hidden_warm", "minimized", "retired"]
PanelPlacement = Literal["beside_pill", "floating", "split", "rex_layer"]
PanelInputEventType = Literal[
    "pointer_down",
    "pointer_up",
    "pointer_move",
    "key_down",
    "key_up",
    "scroll",
    "text_input",
]
TrustState = Literal[
    "compiled_only",
    "semantically_verified",
    "provisional_understanding",
    "timed_credit",
    "human_approved",
]

PANEL_KINDS: frozenset[str] = frozenset({"glyph", "local_app", "rune_app", "terminal"})
PANEL_VISIBILITIES: frozenset[str] = frozenset(
    {"visible", "hidden_warm", "minimized", "retired"}
)
PANEL_PLACEMENTS: frozenset[str] = frozenset(
    {"beside_pill", "floating", "split", "rex_layer"}
)
PANEL_INPUT_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "pointer_down",
        "pointer_up",
        "pointer_move",
        "key_down",
        "key_up",
        "scroll",
        "text_input",
    }
)
TRUST_STATES: frozenset[str] = frozenset(
    {
        "compiled_only",
        "semantically_verified",
        "provisional_understanding",
        "timed_credit",
        "human_approved",
    }
)
RESTRICTED_TRUST_STATES: frozenset[str] = frozenset(
    {"semantically_verified", "human_approved"}
)

# Mirrors crates/engine-core/src/limits.rs `SIDE_PANELS_LIVE_MAX` (value = 4).
SIDE_PANELS_LIVE_MAX: int = LIMITS.source_snapshot_requests_max

PANEL_SURFACE_PROTOCOL = "panel-surface.v1"
PANEL_SURFACE_MAGIC = b"SPV1"
# Little-endian header: magic(4s), width(u32), height(u32), stride(u32), seq(u32), flags(u32).
PANEL_SURFACE_HEADER_STRUCT = struct.Struct("<4sIIIII")


class PanelSurfaceFlag(IntFlag):
    """Bit flags stored in the `panel-surface.v1` SHM header."""

    READY = auto()
    DOUBLE_BUFFERED = auto()
    ACTIVE_BACK = auto()


PANEL_SURFACE_FLAG_READY = int(PanelSurfaceFlag.READY)
PANEL_SURFACE_FLAG_DOUBLE_BUFFERED = int(PanelSurfaceFlag.DOUBLE_BUFFERED)
PANEL_SURFACE_FLAG_ACTIVE_BACK = int(PanelSurfaceFlag.ACTIVE_BACK)

_STATE_FILENAME = "panel_mux_state.json"
_STATE_LOCK_FILENAME = "panel_mux_state.lock"
_PANEL_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
_SHA256_HEX_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")

_DEFAULT_SURFACE_WIDTH = LIMITS.composer_failure_text_max
_DEFAULT_SURFACE_HEIGHT = LIMITS.composer_failure_text_max
_RGBA_BYTES_PER_PIXEL = len(b"BGRA")
_NONCE_BYTES = len(b"0123456789abcdef0123456789abcdef")
_UDS_PATH_LIMIT = LIMITS.approval_glyph_panel_name_chars_max
_SHORT_ID_LEN = LIMITS.command_stream_prefix_chars

_SAFE_BASE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "PATH",
        "PYTHONPATH",
        "TEMP",
        "TERM",
        "TMP",
        "TMPDIR",
        "TZ",
        "VIRTUAL_ENV",
    }
)
_SENSITIVE_ENV_EXACT: frozenset[str] = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "DOCKER_PASSWORD",
        "GEMINI_API_KEY",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GOOGLE_API_KEY",
        "HF_TOKEN",
        "HUGGING_FACE_HUB_TOKEN",
        "NPM_TOKEN",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "OSC7577_TOKEN",
        "PYPI_TOKEN",
        "SSH_AUTH_SOCK",
        "SYNTH_API_KEY",
    }
)
_SENSITIVE_ENV_PREFIXES: tuple[str, ...] = (
    "ANTHROPIC_",
    "AWS_",
    "GEMINI_",
    "GH_",
    "GITHUB_",
    "GOOGLE_API",
    "MODAL_",
    "OPENAI_",
    "OPENROUTER_",
    "OSC7577_",
    "REX_",
    "STRIPE_",
    "SYNTH_",
)
_SENSITIVE_ENV_SUFFIXES: tuple[str, ...] = (
    "_APIKEY",
    "_AUTH",
    "_BEARER",
    "_COOKIE",
    "_CREDENTIAL",
    "_CREDENTIALS",
    "_JWT",
    "_KEY",
    "_PASSWD",
    "_PASSWORD",
    "_PRIVATE_KEY",
    "_SECRET",
    "_TOKEN",
)
_SENSITIVE_ENV_SUBSTRINGS: tuple[str, ...] = (
    "API_KEY",
    "APIKEY",
    "CREDENTIAL",
    "PASSWD",
    "PASSWORD",
    "PRIVATE_KEY",
    "SECRET",
    "TOKEN",
)


# ---------------------------------------------------------------- typed errors


class PanelMuxError(ValueError):
    """Base typed error for supervised panel runner operations."""

    code: str = "panel_mux_error"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        panel_id: str | None = None,
    ) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        self.panel_id = panel_id

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": str(self)}
        if self.panel_id is not None:
            payload["panel_id"] = self.panel_id
        return payload


class PanelLimitExceededError(PanelMuxError):
    """Raised when registering another live panel exceeds `SIDE_PANELS_LIVE_MAX`."""

    code: str = "panel_limit_exceeded"


class PanelTrustPromotionError(PanelMuxError):
    """Raised when an unprivileged caller attempts to set restricted trust states."""

    code: str = "panel_trust_promotion_refused"


class PanelNotFoundError(PanelMuxError):
    """Raised when a panel ID is not present in the registry."""

    code: str = "panel_not_found"


class PanelProtocolError(PanelMuxError):
    """Raised on malformed `panel-surface.v1` SHM headers or UDS frames."""

    code: str = "panel_protocol_error"


class PanelLaunchError(PanelMuxError):
    """Raised when a supervised child process cannot be launched."""

    code: str = "panel_launch_error"


class PanelInvalidArgumentError(PanelMuxError):
    """Raised when caller arguments violate closed enums or bounds."""

    code: str = "panel_invalid_argument"


# ---------------------------------------------------------------- helpers


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _reject_json_constant(token: str) -> Any:
    raise PanelMuxError(
        f"disallowed JSON constant {token!r} in panel registry",
        code="panel_registry_corrupt",
    )


def _ensure_private_dir(path: Path) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = os.lstat(path)
    except OSError as exc:
        raise PanelMuxError(
            f"cannot inspect panel state directory {path}: {exc}",
            code="panel_registry_corrupt",
        ) from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise PanelMuxError(
            f"panel state directory must be a real non-symlink directory: {path}",
            code="panel_registry_symlink_refused",
        )
    os.chmod(path, 0o700)


def _refuse_symlink_target(path: Path, label: str = "panel state file") -> None:
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise PanelMuxError(
            f"cannot inspect {label} {path}: {exc}",
            code="panel_registry_corrupt",
        ) from exc
    if stat.S_ISLNK(existing.st_mode):
        raise PanelMuxError(
            f"{label} must not be a symlink: {path}",
            code="panel_registry_symlink_refused",
        )
    if not stat.S_ISREG(existing.st_mode):
        raise PanelMuxError(
            f"{label} must be a regular file: {path}",
            code="panel_registry_corrupt",
        )


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    _ensure_private_dir(path.parent)
    _refuse_symlink_target(path, "panel registry")
    encoded = (
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
        + "\n"
    ).encode("utf-8")
    candidate: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as pending:
            candidate = Path(pending.name)
            os.chmod(candidate, 0o600)
            pending.write(encoded)
            pending.flush()
            os.fsync(pending.fileno())
        os.replace(candidate, path)
        os.chmod(path, 0o600)
        candidate = None
    finally:
        if candidate is not None:
            candidate.unlink(missing_ok=True)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    _ensure_private_dir(path.parent)
    _refuse_symlink_target(path, "panel output file")
    candidate: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as pending:
            candidate = Path(pending.name)
            os.chmod(candidate, 0o600)
            pending.write(data)
            pending.flush()
            os.fsync(pending.fileno())
        os.replace(candidate, path)
        os.chmod(path, 0o600)
        candidate = None
    finally:
        if candidate is not None:
            candidate.unlink(missing_ok=True)


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        cleaned, _ = redact(value)
        return cleaned
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            key_lower = key_str.lower()
            if (
                key_lower != "last_key"
                and (
                    is_sensitive_env_key(key_str)
                    or key_lower in {"nonce", "bearer", "authorization"}
                )
            ):
                result[key_str] = "[REDACTED:credential_assignment]"
            else:
                result[key_str] = _redact_value(item)
        return result
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_value(item) for item in value]
    return value


def _validate_panel_id(panel_id: str) -> str:
    if not isinstance(panel_id, str) or not panel_id.strip():
        raise PanelInvalidArgumentError("panel_id must be a non-empty string")
    clean = panel_id.strip()
    if len(clean) > LIMITS.plugin_host_identity_chars_max:
        raise PanelInvalidArgumentError(
            f"panel_id exceeds maximum length {LIMITS.plugin_host_identity_chars_max}",
            panel_id=clean,
        )
    if not _PANEL_ID_PATTERN.match(clean):
        raise PanelInvalidArgumentError(
            f"panel_id contains invalid characters: {clean!r}",
            panel_id=clean,
        )
    return clean


def _validate_kind(kind: str) -> PanelKind:
    if kind not in PANEL_KINDS:
        raise PanelInvalidArgumentError(
            f"panel kind must be one of {sorted(PANEL_KINDS)}, got {kind!r}"
        )
    return kind  # type: ignore[return-value]


def _normalize_visibility(visibility: str) -> PanelVisibility:
    if visibility == "hidden":
        return "hidden_warm"
    if visibility not in PANEL_VISIBILITIES:
        raise PanelInvalidArgumentError(
            f"visibility must be one of {sorted(PANEL_VISIBILITIES)}, got {visibility!r}"
        )
    return visibility  # type: ignore[return-value]


def _validate_placement(placement: str) -> PanelPlacement:
    if placement not in PANEL_PLACEMENTS:
        raise PanelInvalidArgumentError(
            f"placement must be one of {sorted(PANEL_PLACEMENTS)}, got {placement!r}"
        )
    return placement  # type: ignore[return-value]


def _validate_trust_state(
    trust_state: str, *, allow_privileged_trust: bool = False, panel_id: str | None = None
) -> TrustState:
    if trust_state not in TRUST_STATES:
        raise PanelInvalidArgumentError(
            f"trust_state must be one of {sorted(TRUST_STATES)}, got {trust_state!r}",
            panel_id=panel_id,
        )
    if trust_state in RESTRICTED_TRUST_STATES and not allow_privileged_trust:
        raise PanelTrustPromotionError(
            f"panel_trust_promotion_refused: agents cannot unilaterally set trust_state={trust_state!r}",
            panel_id=panel_id,
        )
    return trust_state  # type: ignore[return-value]


def _validate_command(command: Sequence[str] | None, *, label: str) -> list[str] | None:
    if command is None:
        return None
    if isinstance(command, (str, bytes)) or not isinstance(command, Sequence):
        raise PanelInvalidArgumentError(f"{label} must be a sequence of non-empty strings")
    items = list(command)
    if not items:
        raise PanelInvalidArgumentError(f"{label} must not be empty")
    if len(items) > LIMITS.mcp_stdio_argv_max:
        raise PanelInvalidArgumentError(
            f"{label} exceeds maximum argv length {LIMITS.mcp_stdio_argv_max}"
        )
    clean: list[str] = []
    for entry in items:
        if not isinstance(entry, str) or not entry or "\x00" in entry:
            raise PanelInvalidArgumentError(f"{label} entries must be non-empty strings")
        clean.append(entry)
    return clean


def _allocate_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _hash_regular_file_nofollow(path: Path) -> str | None:
    """Return lowercase SHA-256 hex digest of a regular file without following symlinks."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError:
        return None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            return None
        hasher = hashlib.sha256()
        chunk_size = LIMITS.blob_read_page_bytes
        while True:
            chunk = os.read(fd, chunk_size)
            if not chunk:
                break
            hasher.update(chunk)
        return hasher.hexdigest()
    except OSError:
        return None
    finally:
        os.close(fd)


def _canonical_target_path(raw_path: str | Path, workspace: Path | None) -> str:
    candidate = Path(raw_path)
    if not candidate.is_absolute() and workspace is not None:
        candidate = workspace / candidate
    return str(candidate.expanduser().resolve(strict=False))


def _normalize_evidence_identity(
    evidence_identity: Mapping[str, Any] | None,
    *,
    workspace: Path | None,
) -> dict[str, Any] | None:
    if evidence_identity is None:
        return None
    if not isinstance(evidence_identity, Mapping):
        raise PanelInvalidArgumentError("evidence_identity must be a JSON object")

    target_files: dict[str, str] = {}

    def _add_binding(raw_path: object, raw_sha: object) -> None:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise PanelInvalidArgumentError("evidence_identity target path must be a non-empty string")
        if not isinstance(raw_sha, str) or not _SHA256_HEX_PATTERN.match(raw_sha.strip()):
            raise PanelInvalidArgumentError(
                f"evidence_identity SHA-256 for {raw_path!r} must be a 64-char hex digest"
            )
        target_files[_canonical_target_path(raw_path.strip(), workspace)] = raw_sha.strip().lower()

    raw_map = evidence_identity.get("target_files")
    if raw_map is not None:
        if not isinstance(raw_map, Mapping):
            raise PanelInvalidArgumentError("evidence_identity.target_files must be a mapping")
        for path_key, digest_val in raw_map.items():
            _add_binding(path_key, digest_val)

    raw_files = evidence_identity.get("files")
    if raw_files is not None:
        if not isinstance(raw_files, list):
            raise PanelInvalidArgumentError("evidence_identity.files must be a list")
        for item in raw_files:
            if not isinstance(item, Mapping):
                raise PanelInvalidArgumentError("evidence_identity.files items must be objects")
            _add_binding(item.get("path"), item.get("sha256"))

    if "target_path" in evidence_identity or "target_sha256" in evidence_identity:
        _add_binding(evidence_identity.get("target_path"), evidence_identity.get("target_sha256"))
    elif "path" in evidence_identity and "sha256" in evidence_identity:
        _add_binding(evidence_identity.get("path"), evidence_identity.get("sha256"))

    normalized: dict[str, Any] = {
        k: _redact_value(v)
        for k, v in evidence_identity.items()
        if k not in {"target_files", "files", "target_path", "target_sha256", "path", "sha256"}
    }
    normalized["target_files"] = dict(sorted(target_files.items()))
    return normalized


# ---------------------------------------------------------------- env scrubbing


def generate_panel_nonce() -> str:
    """Return a fresh random 256-bit hex per-panel bearer nonce."""
    return secrets.token_hex(_NONCE_BYTES)


def is_sensitive_env_key(key: str) -> bool:
    """Return True if ``key`` looks like a credential, token, API key, or ambient host var."""
    upper = key.strip().upper()
    if not upper:
        return True
    if upper in _SENSITIVE_ENV_EXACT:
        return True
    if any(upper.startswith(prefix) for prefix in _SENSITIVE_ENV_PREFIXES):
        return True
    if any(upper.endswith(suffix) for suffix in _SENSITIVE_ENV_SUFFIXES):
        return True
    return any(token in upper for token in _SENSITIVE_ENV_SUBSTRINGS)


def build_scrubbed_panel_env(
    *,
    panel_id: str,
    panel_kind: PanelKind,
    nonce: str,
    mux_sock: str | Path | None = None,
    shm_path: str | Path | None = None,
    port: int | None = None,
    base_env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Construct a scrubbed environment for a supervised `local_app` or `rune_app` child.

    Strips ALL parent secrets, tokens, API keys, AWS_* vars, OSC7577_TOKEN, and ambient
    variables, retaining only a minimal safe POSIX runtime allowlist plus the explicit
    `SYNTH_PANEL_*` descriptors required for this panel.
    """
    clean_panel_id = _validate_panel_id(panel_id)
    clean_kind = _validate_kind(panel_kind)
    if not isinstance(nonce, str) or not _SHA256_HEX_PATTERN.match(nonce):
        raise PanelInvalidArgumentError(
            "panel nonce must be a 64-character random 256-bit hex string",
            panel_id=clean_panel_id,
        )

    source = os.environ if base_env is None else base_env
    scrubbed: dict[str, str] = {}
    for key, value in source.items():
        if key in _SAFE_BASE_ENV_KEYS and not is_sensitive_env_key(key):
            scrubbed[key] = str(value)

    if extra_env is not None:
        for key, value in extra_env.items():
            if not isinstance(key, str) or not key:
                continue
            if key.upper().startswith("SYNTH_PANEL_"):
                continue
            if is_sensitive_env_key(key):
                continue
            scrubbed[key] = str(value)

    scrubbed["SYNTH_PANEL_ID"] = clean_panel_id
    scrubbed["SYNTH_PANEL_KIND"] = clean_kind
    scrubbed["SYNTH_PANEL_NONCE"] = nonce
    if mux_sock is not None:
        scrubbed[PANEL_SOCKET] = str(mux_sock)
    if shm_path is not None:
        scrubbed["SYNTH_PANEL_SHM_PATH"] = str(shm_path)
    if port is not None:
        if isinstance(port, bool) or not isinstance(port, int) or port <= 0:
            raise PanelInvalidArgumentError(
                "port must be a positive integer", panel_id=clean_panel_id
            )
        scrubbed["SYNTH_PANEL_PORT"] = str(port)
    return scrubbed


# ---------------------------------------------------------------- panel-surface.v1 SHM + PNG


@dataclass(frozen=True, slots=True)
class PanelSurfaceFrame:
    """Consistent BGRA pixel frame read from a `panel-surface.v1` SHM file."""

    width: int
    height: int
    stride: int
    seq: int
    flags: int
    bgra: bytes


def _png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(chunk_type)
    crc = zlib.crc32(payload, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", crc)


def encode_bgra_to_png(
    width: int,
    height: int,
    bgra: bytes | bytearray | memoryview,
    *,
    stride: int | None = None,
    text_metadata: Mapping[str, str] | None = None,
) -> bytes:
    """Encode a BGRA pixel buffer to a valid RGBA PNG using only Python stdlib."""
    if width <= 0 or height <= 0:
        raise PanelProtocolError("PNG width and height must be positive integers")
    row_bytes = width * _RGBA_BYTES_PER_PIXEL
    effective_stride = row_bytes if stride is None else int(stride)
    if effective_stride < row_bytes:
        raise PanelProtocolError(
            f"stride {effective_stride} is smaller than width * 4 ({row_bytes})"
        )
    expected_len = effective_stride * height
    view = memoryview(bgra)
    if len(view) < expected_len:
        raise PanelProtocolError(
            f"BGRA buffer length {len(view)} is smaller than stride * height ({expected_len})"
        )

    raw_rows = bytearray()
    for row in range(height):
        raw_rows.append(0)  # PNG filter type 0 (None)
        row_start = row * effective_stride
        row_slice = view[row_start : row_start + row_bytes]
        for px in range(0, row_bytes, _RGBA_BYTES_PER_PIXEL):
            b = row_slice[px]
            g = row_slice[px + 1]
            r = row_slice[px + 2]
            a = row_slice[px + 3]
            raw_rows.append(r)
            raw_rows.append(g)
            raw_rows.append(b)
            raw_rows.append(a)

    # Bit depth 8, color type 6 (RGBA), compression 0, filter 0, interlace 0.
    bit_depth = len(b"01234567")
    color_type_rgba = len(b"012345")
    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, color_type_rgba, 0, 0, 0)
    parts = [b"\x89PNG\r\n\x1a\n", _png_chunk(b"IHDR", ihdr)]
    if text_metadata:
        for raw_key, raw_val in sorted(text_metadata.items()):
            clean_key, _ = redact(str(raw_key))
            clean_val, _ = redact(str(raw_val))
            key_bytes = clean_key.encode("latin-1", errors="ignore")
            val_bytes = clean_val.encode("latin-1", errors="ignore")
            if key_bytes:
                parts.append(_png_chunk(b"tEXt", key_bytes + b"\x00" + val_bytes))
    parts.append(_png_chunk(b"IDAT", zlib.compress(bytes(raw_rows))))
    parts.append(_png_chunk(b"IEND", b""))
    return b"".join(parts)


def write_shm_bgra_frame(
    shm_path: Path | str,
    width: int,
    height: int,
    bgra: bytes | bytearray,
    *,
    seq: int | None = None,
    stride: int | None = None,
    double_buffer: bool = True,
) -> int:
    """Write a `panel-surface.v1` BGRA frame into ``shm_path`` (`0o600`) with double-buffering."""
    if width <= 0 or height <= 0:
        raise PanelProtocolError("frame width and height must be positive")
    row_bytes = width * _RGBA_BYTES_PER_PIXEL
    effective_stride = row_bytes if stride is None else int(stride)
    if effective_stride < row_bytes:
        raise PanelProtocolError("stride must be >= width * 4")
    frame_size = effective_stride * height
    if len(bgra) != frame_size:
        raise PanelProtocolError(
            f"BGRA payload length {len(bgra)} must equal stride * height ({frame_size})"
        )

    header_size = PANEL_SURFACE_HEADER_STRUCT.size
    buffer_slots = (1 + 1) if double_buffer else 1
    total_size = header_size + frame_size * buffer_slots
    if total_size > LIMITS.image_attachment_bytes_max:
        raise PanelProtocolError(
            f"SHM framebuffer size {total_size} exceeds limit {LIMITS.image_attachment_bytes_max}"
        )

    path = Path(shm_path)
    _ensure_private_dir(path.parent)
    flags_open = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(os.fspath(path), flags_open, 0o600)
    try:
        os.chmod(path, 0o600)
        cur_size = os.fstat(fd).st_size
        prev_seq = 0
        prev_flags = 0
        if cur_size >= header_size:
            raw_hdr = os.pread(fd, header_size, 0)
            magic, _, _, _, cur_seq, cur_flags = PANEL_SURFACE_HEADER_STRUCT.unpack(raw_hdr)
            if magic == PANEL_SURFACE_MAGIC:
                prev_seq = cur_seq
                prev_flags = cur_flags
        if cur_size < total_size:
            os.ftruncate(fd, total_size)

        next_seq = (prev_seq + 1) if seq is None else int(seq)
        if double_buffer:
            prev_active = 1 if (prev_flags & PANEL_SURFACE_FLAG_ACTIVE_BACK) else 0
            write_slot = 0 if prev_active == 1 else 1
            new_flags = PANEL_SURFACE_FLAG_READY | PANEL_SURFACE_FLAG_DOUBLE_BUFFERED
            if write_slot == 1:
                new_flags |= PANEL_SURFACE_FLAG_ACTIVE_BACK
        else:
            write_slot = 0
            new_flags = PANEL_SURFACE_FLAG_READY

        pixel_offset = header_size + write_slot * frame_size
        with mmap.mmap(fd, total_size, access=mmap.ACCESS_WRITE) as mm:
            mm[pixel_offset : pixel_offset + frame_size] = bgra
            mm.flush()
            packed_hdr = PANEL_SURFACE_HEADER_STRUCT.pack(
                PANEL_SURFACE_MAGIC,
                width,
                height,
                effective_stride,
                next_seq,
                new_flags,
            )
            mm[0:header_size] = packed_hdr
            mm.flush()
        return next_seq
    finally:
        os.close(fd)


def read_shm_bgra_frame(
    shm_path: Path | str,
    *,
    max_bytes: int | None = None,
) -> PanelSurfaceFrame:
    """Read a consistent `panel-surface.v1` BGRA frame from ``shm_path`` without following symlinks."""
    path = Path(shm_path)
    limit = LIMITS.image_attachment_bytes_max if max_bytes is None else int(max_bytes)
    header_size = PANEL_SURFACE_HEADER_STRUCT.size
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise PanelProtocolError(f"SHM surface file unreadable: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise PanelProtocolError("SHM surface path must be a regular non-symlink file")
    if st.st_size < header_size:
        raise PanelProtocolError("SHM surface file is smaller than panel-surface.v1 header")
    if st.st_size > limit:
        raise PanelProtocolError(
            f"SHM surface file size {st.st_size} exceeds max {limit} bytes"
        )

    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(os.fspath(path), open_flags)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_size < header_size or fst.st_size > limit:
            raise PanelProtocolError("SHM surface file failed post-open bounds check")
        with mmap.mmap(fd, fst.st_size, access=mmap.ACCESS_READ) as mm:
            attempts = LIMITS.harbor_source_snapshot_attempts
            for _ in range(attempts):
                magic, width, height, stride, seq_before, flags = (
                    PANEL_SURFACE_HEADER_STRUCT.unpack(mm[0:header_size])
                )
                if magic != PANEL_SURFACE_MAGIC:
                    raise PanelProtocolError(
                        f"invalid panel-surface.v1 magic: {magic!r}"
                    )
                if not (flags & PANEL_SURFACE_FLAG_READY):
                    raise PanelProtocolError("panel-surface.v1 framebuffer has no ready frame yet")
                if width <= 0 or height <= 0 or stride < width * _RGBA_BYTES_PER_PIXEL:
                    raise PanelProtocolError(
                        f"invalid framebuffer dimensions {width}x{height} stride={stride}"
                    )
                frame_size = stride * height
                slot = (
                    1
                    if (
                        (flags & PANEL_SURFACE_FLAG_DOUBLE_BUFFERED)
                        and (flags & PANEL_SURFACE_FLAG_ACTIVE_BACK)
                    )
                    else 0
                )
                offset = header_size + slot * frame_size
                end = offset + frame_size
                if end > len(mm):
                    raise PanelProtocolError(
                        f"SHM file truncated: need {end} bytes, have {len(mm)}"
                    )
                pixels = bytes(mm[offset:end])
                hdr_after = PANEL_SURFACE_HEADER_STRUCT.unpack(mm[0:header_size])
                if hdr_after[4] == seq_before and hdr_after[5] == flags:
                    return PanelSurfaceFrame(
                        width=width,
                        height=height,
                        stride=stride,
                        seq=seq_before,
                        flags=flags,
                        bgra=pixels,
                    )
        raise PanelProtocolError("SHM framebuffer changed concurrently during read")
    finally:
        os.close(fd)


# ---------------------------------------------------------------- panel-surface.v1 UDS channel


def _short_socket_directory(state_dir: Path) -> Path:
    """Prefer the caller's isolated temporary directory when a full socket path fits."""
    run_hash = _sha256_hex(os.fsencode(state_dir.resolve()))[:_SHORT_ID_LEN]
    name = f"spmux-{run_hash}"
    root = Path(tempfile.gettempdir())
    candidate = root / name / f"{'0' * _SHORT_ID_LEN}.sock"
    if len(os.fsencode(candidate)) >= _UDS_PATH_LIMIT and Path("/tmp").is_dir():
        root = Path("/tmp")
    return root / name


def _make_uds_socket_path(state_dir: Path, panel_id: str) -> tuple[Path, Path | None]:
    """Return a `0o700`-parented Unix domain socket path that stays under AF_UNIX length limits."""
    panel_hash = _sha256_hex(panel_id.encode("utf-8"))
    short_panel = panel_hash[0:_SHORT_ID_LEN]
    preferred_dir = state_dir / "panels"
    _ensure_private_dir(preferred_dir)
    preferred = preferred_dir / f"{short_panel}.sock"
    if len(str(preferred).encode("utf-8")) < _UDS_PATH_LIMIT:
        return preferred, None

    short_dir = _short_socket_directory(state_dir)
    _ensure_private_dir(short_dir)
    return short_dir / f"{short_panel}.sock", short_dir


class PanelSurfaceChannel:
    """Host-side `panel-surface.v1` UDS control channel + `0o600` SHM framebuffer owner."""

    def __init__(
        self,
        *,
        panel_id: str,
        state_dir: Path,
        nonce: str,
        width: int = _DEFAULT_SURFACE_WIDTH,
        height: int = _DEFAULT_SURFACE_HEIGHT,
    ) -> None:
        self.panel_id = _validate_panel_id(panel_id)
        self.state_dir = Path(state_dir)
        self._nonce = nonce
        self.width = width
        self.height = height
        self._lock = threading.Lock()
        self._closed = False
        self._peer_connected = threading.Event()
        self._frame_event = threading.Event()
        self._visibility_event = threading.Event()
        self._snapshot_event = threading.Event()
        self._state_event = threading.Event()

        self._peer_sock: socket.socket | None = None
        self._pending_messages: list[dict[str, Any]] = []
        self.peer_authenticated = False
        self.last_frame_seq = 0
        self.last_visibility_ack: dict[str, Any] | None = None
        self.last_snapshot_ack: dict[str, Any] | None = None
        self.last_state_update: dict[str, Any] | None = None
        self.state_update_count = 0
        self.child_state: dict[str, Any] = {}
        self.received_messages: list[dict[str, Any]] = []

        panels_dir = self.state_dir / "panels"
        _ensure_private_dir(panels_dir)
        short_hash = _sha256_hex(self.panel_id.encode("utf-8"))[0:_SHORT_ID_LEN]
        self.shm_path = panels_dir / f"{short_hash}.shm"
        self._init_shm_file()

        self.sock_path, self._external_sock_dir = _make_uds_socket_path(
            self.state_dir, self.panel_id
        )
        self.sock_path.unlink(missing_ok=True)
        self._server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server_sock.bind(str(self.sock_path))
        os.chmod(self.sock_path, 0o600)
        self._server_sock.listen()
        self._server_sock.settimeout(LIMITS.daemon_connect_retry_seconds)

        self._thread = threading.Thread(
            target=self._serve_loop,
            name=f"panel-surface-{short_hash}",
            daemon=True,
        )
        self._thread.start()

    def _init_shm_file(self) -> None:
        header = PANEL_SURFACE_HEADER_STRUCT.pack(
            PANEL_SURFACE_MAGIC,
            self.width,
            self.height,
            self.width * _RGBA_BYTES_PER_PIXEL,
            0,
            0,
        )
        _atomic_write_bytes(self.shm_path, header)

    def _serve_loop(self) -> None:
        while not self._closed:
            try:
                conn, _ = self._server_sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break

            with self._lock:
                if self._closed:
                    conn.close()
                    break
            conn.settimeout(LIMITS.daemon_connect_retry_seconds)
            buf = bytearray()
            hello = self._read_hello(conn, buf)
            if hello is None:
                # Nothing was sent to it and nothing it sent was used.
                conn.close()
                continue
            with self._lock:
                self.peer_authenticated = True
                self._peer_sock = conn
                pending = list(self._pending_messages)
                self._pending_messages.clear()
            self._peer_connected.set()
            self._handle_child_line(hello)

            for msg in pending:
                self._write_json_line_locked_best_effort(conn, msg)

            max_line = LIMITS.panel_request_frame_bytes_max
            try:
                while not self._closed:
                    while b"\n" in buf:
                        nl = buf.index(b"\n")
                        raw_line = bytes(buf[0:nl])
                        del buf[0 : nl + 1]
                        if not raw_line.strip():
                            continue
                        self._handle_child_line(raw_line)
                    try:
                        chunk = conn.recv(LIMITS.blob_read_page_bytes)
                    except TimeoutError:
                        continue
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if len(buf) > max_line * (1 + 1):
                        break
            finally:
                with self._lock:
                    if self._peer_sock is conn:
                        self._peer_sock = None
                        self._peer_connected.clear()
                try:
                    conn.close()
                except OSError:
                    pass

    def _read_hello(self, conn: socket.socket, buf: bytearray) -> bytes | None:
        """The peer's first line when it is a hello with this channel's nonce, else None. Later bytes stay in BUF."""
        deadline = time.monotonic() + LIMITS.panel_mux_first_frame_seconds
        while b"\n" not in buf:
            if self._closed or time.monotonic() >= deadline or len(buf) > LIMITS.panel_request_frame_bytes_max:
                return None
            try:
                chunk = conn.recv(LIMITS.blob_read_page_bytes)
            except TimeoutError:
                continue
            except OSError:
                return None
            if not chunk:
                return None
            buf.extend(chunk)
        line, _, rest = bytes(buf).partition(b"\n")
        buf[:] = rest
        try:
            message = json.loads(line.decode("utf-8"))
        except ValueError:
            return None
        nonce = message.get("nonce") if isinstance(message, dict) and message.get("type") == "hello" else None
        if not isinstance(nonce, str) or not hmac.compare_digest(nonce.encode(), self._nonce.encode()):
            return None
        return line

    def _handle_child_line(self, raw_line: bytes) -> None:
        try:
            msg = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return
        if not isinstance(msg, dict):
            return
        msg_type = msg.get("type")
        with self._lock:
            if msg_type == "frame_ready":
                seq = msg.get("seq")
                if isinstance(seq, int) and seq > self.last_frame_seq:
                    self.last_frame_seq = seq
                self._frame_event.set()
            elif msg_type == "visibility_ack":
                self.last_visibility_ack = _redact_value(msg)
                self._visibility_event.set()
            elif msg_type == "snapshot_ack":
                self.last_snapshot_ack = _redact_value(msg)
                if isinstance(msg.get("state"), Mapping):
                    self.child_state = _redact_value(msg["state"])
                self._snapshot_event.set()
            elif msg_type == "state_update":
                state_obj = (
                    msg.get("state")
                    if isinstance(msg.get("state"), Mapping)
                    else msg.get("payload")
                )
                if isinstance(state_obj, Mapping):
                    self.child_state = _redact_value(state_obj)
                self.last_state_update = _redact_value(msg)
                self.state_update_count += 1
                self._state_event.set()
            elif msg_type == "state" and isinstance(msg.get("state"), Mapping):
                self.child_state = _redact_value(msg["state"])
                self.state_update_count += 1
                self._state_event.set()

            redacted_msg = _redact_value(msg)
            self.received_messages.append(redacted_msg)
            cap = LIMITS.diagnostic_events_max
            if len(self.received_messages) > cap:
                del self.received_messages[0 : len(self.received_messages) - cap]

    def _write_json_line_locked_best_effort(
        self, sock: socket.socket, payload: Mapping[str, Any]
    ) -> bool:
        try:
            encoded = (
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode("utf-8")
            sock.sendall(encoded)
            return True
        except OSError:
            return False

    def send_message(self, payload: Mapping[str, Any]) -> bool:
        envelope = {
            "protocol": PANEL_SURFACE_PROTOCOL,
            "panel_id": self.panel_id,
            **payload,
        }
        with self._lock:
            if self._closed:
                return False
            if self._peer_sock is None:
                self._pending_messages.append(envelope)
                cap = LIMITS.diagnostic_events_max
                if len(self._pending_messages) > cap:
                    del self._pending_messages[0 : len(self._pending_messages) - cap]
                return False
            return self._write_json_line_locked_best_effort(self._peer_sock, envelope)

    def send_visibility_changed(
        self, visibility: PanelVisibility, *, idle_throttle: bool | None = None
    ) -> bool:
        throttle = (
            visibility in {"hidden_warm", "minimized"}
            if idle_throttle is None
            else bool(idle_throttle)
        )
        self._visibility_event.clear()
        return self.send_message(
            {
                "type": "visibility_changed",
                "visibility": visibility,
                "idle_throttle": throttle,
            }
        )

    def send_resize(self, width: int, height: int) -> bool:
        if width <= 0 or height <= 0:
            raise PanelInvalidArgumentError(
                "resize width and height must be positive", panel_id=self.panel_id
            )
        self.width = int(width)
        self.height = int(height)
        return self.send_message({"type": "resize", "width": self.width, "height": self.height})

    def send_input(self, payload: Mapping[str, Any]) -> bool:
        return self.send_message({"type": "input", "payload": dict(payload)})

    def send_state_update(self, payload: Mapping[str, Any]) -> bool:
        return self.send_message({"type": "state_update", "payload": dict(payload)})

    def send_snapshot_request(self, request_id: str | None = None) -> str:
        req_id = request_id or f"snap-{secrets.token_hex(len(b'01234567'))}"
        self._snapshot_event.clear()
        self.send_message({"type": "snapshot_request", "request_id": req_id})
        return req_id

    def send_shutdown(self) -> bool:
        return self.send_message({"type": "shutdown"})

    def wait_for_peer(self, timeout: float | None = None) -> bool:
        wait = LIMITS.panel_mux_answer_timeout_seconds if timeout is None else float(timeout)
        return self._peer_connected.wait(timeout=wait)

    def wait_for_frame(self, min_seq: int = 1, timeout: float | None = None) -> bool:
        wait = LIMITS.panel_mux_answer_timeout_seconds if timeout is None else float(timeout)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            with self._lock:
                if self.last_frame_seq >= min_seq:
                    return True
            try:
                frame = read_shm_bgra_frame(self.shm_path)
                if frame.seq >= min_seq:
                    with self._lock:
                        self.last_frame_seq = frame.seq
                    return True
            except PanelProtocolError:
                pass
            self._frame_event.wait(timeout=LIMITS.daemon_connect_retry_seconds)
            self._frame_event.clear()
        return False

    def wait_for_visibility_ack(
        self, expected_visibility: str, timeout: float | None = None
    ) -> dict[str, Any] | None:
        wait = LIMITS.panel_mux_answer_timeout_seconds if timeout is None else float(timeout)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            with self._lock:
                ack = self.last_visibility_ack
                if ack is not None and ack.get("visibility") == expected_visibility:
                    return dict(ack)
            self._visibility_event.wait(timeout=LIMITS.daemon_connect_retry_seconds)
            self._visibility_event.clear()
        return None

    def wait_for_state_update(
        self,
        *,
        min_count: int = 1,
        predicate: Any = None,
        timeout: float | None = None,
    ) -> dict[str, Any] | None:
        """Wait for a guest ``state_update`` UDS ack satisfying optional ``min_count`` and ``predicate``."""
        wait = LIMITS.panel_mux_answer_timeout_seconds if timeout is None else float(timeout)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            with self._lock:
                ack = self.last_state_update
                count = self.state_update_count
                if ack is not None and count >= min_count:
                    ack_copy = dict(ack)
                    if predicate is None or predicate(ack_copy):
                        return ack_copy
            self._state_event.wait(timeout=LIMITS.daemon_connect_retry_seconds)
            self._state_event.clear()
        return None

    def read_frame(self) -> PanelSurfaceFrame:
        return read_shm_bgra_frame(self.shm_path)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            peer = self._peer_sock
            self._peer_sock = None
        if peer is not None:
            self._write_json_line_locked_best_effort(
                peer,
                {
                    "protocol": PANEL_SURFACE_PROTOCOL,
                    "panel_id": self.panel_id,
                    "type": "shutdown",
                },
            )
            try:
                peer.close()
            except OSError:
                pass
        try:
            self._server_sock.close()
        except OSError:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=LIMITS.transport_child_exit_seconds)
        self.sock_path.unlink(missing_ok=True)
        self.shm_path.unlink(missing_ok=True)
        if self._external_sock_dir is not None:
            try:
                if self._external_sock_dir.exists() and not any(
                    self._external_sock_dir.iterdir()
                ):
                    self._external_sock_dir.rmdir()
            except OSError:
                pass


# ---------------------------------------------------------------- panel record & manager


@dataclass
class PanelRecord:
    """Durable metadata for one registered dynamic panel."""

    panel_id: str
    title: str
    kind: PanelKind
    owner_role: str = "visualizer"
    visibility: PanelVisibility = "hidden_warm"
    status: str = "active"
    trust_state: TrustState = "compiled_only"
    placement: PanelPlacement = "beside_pill"
    bounds: dict[str, int] | None = None
    focus: bool = False
    spec: dict[str, Any] = field(default_factory=dict)
    cursor: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    evidence_identity: dict[str, Any] | None = None
    read_only_roots: list[str] = field(default_factory=list)
    launch_command: list[str] | None = None
    snap_command: list[str] | None = None
    cwd: str | None = None
    width: int = _DEFAULT_SURFACE_WIDTH
    height: int = _DEFAULT_SURFACE_HEIGHT
    pid: int | None = None
    last_pid: int | None = None
    exit_code: int | None = None
    restart_count: int = 0
    port: int | None = None
    endpoint: str | None = None
    mux_sock: str | None = None
    shm_path: str | None = None
    nonce_sha256: str | None = None
    stale: bool = False
    invalidation_reason: str | None = None
    invalidated_targets: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=_utc_now)
    updated_at: str = field(default_factory=_utc_now)
    crashed_at: str | None = None
    retired_at: str | None = None
    launch: Launch | None = None
    server: str | None = None  # the running panel server that answers for this panel (`panel_lease`)
    asked: int = 0  # counts the agent's show and hide calls, so that a repeated show is seen as a new one
    output: str | None = None  # what an approved program prints

    def to_dict(self) -> dict[str, Any]:
        return {
            "panel_id": self.panel_id,
            "title": self.title,
            "kind": self.kind,
            "owner_role": self.owner_role,
            "visibility": self.visibility,
            "status": self.status,
            "trust_state": self.trust_state,
            "placement": self.placement,
            "bounds": dict(self.bounds) if self.bounds is not None else None,
            "focus": self.focus,
            "spec": _redact_value(self.spec),
            "cursor": self.cursor,
            "payload": _redact_value(self.payload),
            "evidence_identity": (
                dict(self.evidence_identity)
                if self.evidence_identity is not None
                else None
            ),
            "read_only_roots": list(self.read_only_roots),
            "launch_command": (
                list(self.launch_command) if self.launch_command is not None else None
            ),
            "snap_command": (
                list(self.snap_command) if self.snap_command is not None else None
            ),
            "cwd": self.cwd,
            "width": self.width,
            "height": self.height,
            "pid": self.pid,
            "last_pid": self.last_pid,
            "exit_code": self.exit_code,
            "restart_count": self.restart_count,
            "port": self.port,
            "endpoint": self.endpoint,
            "mux_sock": self.mux_sock,
            "shm_path": self.shm_path,
            "nonce_sha256": self.nonce_sha256,
            "stale": self.stale,
            "invalidation_reason": self.invalidation_reason,
            "invalidated_targets": list(self.invalidated_targets),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "crashed_at": self.crashed_at,
            "retired_at": self.retired_at,
            "launch": self.launch,
            "server": self.server,
            "asked": self.asked,
            "output": self.output,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> PanelRecord:
        return cls(
            panel_id=str(raw["panel_id"]),
            title=str(raw["title"]),
            kind=_validate_kind(str(raw["kind"])),
            owner_role=str(raw.get("owner_role", "visualizer")),
            visibility=_normalize_visibility(str(raw.get("visibility", "hidden_warm"))),
            status=str(raw.get("status", "active")),
            trust_state=raw.get("trust_state", "compiled_only"),
            placement=_validate_placement(str(raw.get("placement", "beside_pill"))),
            bounds=dict(raw["bounds"]) if isinstance(raw.get("bounds"), Mapping) else None,
            focus=bool(raw.get("focus", False)),
            spec=dict(raw.get("spec") or {}),
            cursor=str(raw["cursor"]) if raw.get("cursor") is not None else None,
            payload=dict(raw.get("payload") or {}),
            evidence_identity=(
                dict(raw["evidence_identity"])
                if isinstance(raw.get("evidence_identity"), Mapping)
                else None
            ),
            read_only_roots=list(raw.get("read_only_roots") or []),
            launch_command=(
                list(raw["launch_command"])
                if isinstance(raw.get("launch_command"), list)
                else None
            ),
            snap_command=(
                list(raw["snap_command"])
                if isinstance(raw.get("snap_command"), list)
                else None
            ),
            cwd=str(raw["cwd"]) if raw.get("cwd") is not None else None,
            width=int(raw.get("width", _DEFAULT_SURFACE_WIDTH)),
            height=int(raw.get("height", _DEFAULT_SURFACE_HEIGHT)),
            pid=int(raw["pid"]) if raw.get("pid") is not None else None,
            last_pid=int(raw["last_pid"]) if raw.get("last_pid") is not None else None,
            exit_code=int(raw["exit_code"]) if raw.get("exit_code") is not None else None,
            restart_count=int(raw.get("restart_count", 0)),
            port=int(raw["port"]) if raw.get("port") is not None else None,
            endpoint=str(raw["endpoint"]) if raw.get("endpoint") is not None else None,
            mux_sock=str(raw["mux_sock"]) if raw.get("mux_sock") is not None else None,
            shm_path=str(raw["shm_path"]) if raw.get("shm_path") is not None else None,
            nonce_sha256=(
                str(raw["nonce_sha256"]) if raw.get("nonce_sha256") is not None else None
            ),
            stale=bool(raw.get("stale", False)),
            invalidation_reason=(
                str(raw["invalidation_reason"])
                if raw.get("invalidation_reason") is not None
                else None
            ),
            invalidated_targets=list(raw.get("invalidated_targets") or []),
            created_at=str(raw.get("created_at") or _utc_now()),
            updated_at=str(raw.get("updated_at") or _utc_now()),
            crashed_at=(
                str(raw["crashed_at"]) if raw.get("crashed_at") is not None else None
            ),
            retired_at=(
                str(raw["retired_at"]) if raw.get("retired_at") is not None else None
            ),
            launch=_read_launch(raw.get("launch")),
            server=str(raw["server"]) if raw.get("server") is not None else None,
            asked=int(raw.get("asked", 0)),
            output=str(raw["output"]) if raw.get("output") is not None else None,
        )


def _read_launch(raw: object) -> Launch | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping) or set(raw) != Launch.__required_keys__:
        raise ValueError("launch fields")
    return Launch(state=LaunchState(raw["state"]).value, effect=str(raw["effect"]), digest=str(raw["digest"]),
                  code=None if raw["code"] is None else str(raw["code"]))


def read_panel_records(state_path: Path) -> dict[str, PanelRecord]:
    """The saved panels of one run. The file is replaced, never written in place, so a reader needs no lock."""
    read_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(state_path, read_flags)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PanelMuxError(
                f"panel registry at {state_path} must not be a symlink",
                code="panel_registry_symlink_refused",
            ) from exc
        raise PanelMuxError(
            f"panel registry at {state_path} is unreadable: {exc}",
            code="panel_registry_corrupt",
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PanelMuxError(
                f"panel registry at {state_path} must be a regular file",
                code="panel_registry_corrupt",
            )
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw_bytes = stream.read(LIMITS.image_attachment_bytes_max + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw_bytes) > LIMITS.image_attachment_bytes_max:
        raise PanelMuxError(
            f"panel registry at {state_path} exceeds maximum size",
            code="panel_registry_corrupt",
        )
    try:
        raw = json.loads(
            raw_bytes.decode("utf-8"), parse_constant=_reject_json_constant
        )
    except PanelMuxError:
        raise
    except (UnicodeDecodeError, ValueError) as exc:
        raise PanelMuxError(
            f"panel registry at {state_path} is unreadable or corrupt: {exc}",
            code="panel_registry_corrupt",
        ) from exc
    panels = raw.get("panels") if isinstance(raw, Mapping) else None
    if not isinstance(panels, Mapping):
        raise PanelMuxError(
            f"panel registry at {state_path} is missing panels map",
            code="panel_registry_corrupt",
        )
    records: dict[str, PanelRecord] = {}
    for pid, entry in panels.items():
        if not isinstance(entry, Mapping):
            raise PanelMuxError(
                f"panel registry entry {pid!r} must be a mapping",
                code="panel_registry_corrupt",
            )
        try:
            records[str(pid)] = PanelRecord.from_dict(entry)
        except (KeyError, TypeError, ValueError) as exc:
            raise PanelMuxError(
                f"panel registry entry {pid!r} is corrupt: {exc}",
                code="panel_registry_corrupt",
            ) from exc
    return records


@dataclass
class _LiveChild:
    proc: subprocess.Popen[bytes] | ProposedProgram
    log_file: Any
    channel: PanelSurfaceChannel | None = None


class SupervisedPanelManager:
    """Supervises out-of-process `local_app` and `rune_app` panels with durable `0o600` state."""

    def __init__(
        self,
        state_dir: Path | str,
        *,
        workspace: Path | str | None = None,
        max_live_panels: int = SIDE_PANELS_LIVE_MAX,
        stop_grace_seconds: float | None = None,
        programs: PanelPrograms | None = None,
    ) -> None:
        """PROGRAMS is set for panels of an outside agent: their commands wait for a person's approval."""
        self._programs = programs
        self._lease = None
        if isinstance(max_live_panels, bool) or max_live_panels <= 0:
            raise PanelInvalidArgumentError("max_live_panels must be a positive integer")
        self.state_dir = Path(state_dir)
        self.workspace = (
            Path(workspace).expanduser().resolve() if workspace is not None else None
        )
        self.max_live_panels = int(max_live_panels)
        self.stop_grace_seconds = (
            float(LIMITS.research_job_stop_grace_seconds)
            if stop_grace_seconds is None
            else float(stop_grace_seconds)
        )
        _ensure_private_dir(self.state_dir)
        self.state_path = self.state_dir / _STATE_FILENAME
        self._lock_path = self.state_dir / _STATE_LOCK_FILENAME
        self._snapshots_dir = self.state_dir / "panel_snapshots"
        self._logs_dir = self.state_dir / "panel_logs"
        self._thread_lock = threading.RLock()
        self._children: dict[str, _LiveChild] = {}
        self._nonces: dict[str, str] = {}
        if programs is not None:
            self._lease = panel_lease.hold(self.state_dir)
        self._atexit_registered = False
        atexit.register(self.close_all)
        self._atexit_registered = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close_all()

    @property
    def _server(self) -> str | None:
        return None if self._lease is None else self._lease.server

    @contextmanager
    def _state_lock(self) -> Iterator[None]:
        _ensure_private_dir(self.state_dir)
        lock_flags = (
            os.O_CREAT
            | os.O_RDWR
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            fd = os.open(self._lock_path, lock_flags, 0o600)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise PanelMuxError(
                    f"panel lock path must not be a symlink: {self._lock_path}",
                    code="panel_registry_symlink_refused",
                ) from exc
            raise PanelMuxError(
                f"unable to open panel lock {self._lock_path}: {exc}",
                code="panel_registry_corrupt",
            ) from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise PanelMuxError(
                    f"panel lock path must be a regular file: {self._lock_path}",
                    code="panel_registry_corrupt",
                )
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _load_records_unlocked(self) -> dict[str, PanelRecord]:
        return read_panel_records(self.state_path)

    def _save_records_unlocked(self, records: Mapping[str, PanelRecord]) -> None:
        payload = {
            "schema": "synth.code.panel-mux-state.v1",
            "max_live_panels": self.max_live_panels,
            "updated_at": _utc_now(),
            "panels": {
                pid: records[pid].to_dict() for pid in sorted(records)
            },
        }
        _atomic_write_json(self.state_path, payload)

    def panel_nonce(self, panel_id: str) -> str | None:
        """Return the in-memory per-panel bearer nonce for host-side verification only."""
        with self._thread_lock:
            return self._nonces.get(panel_id)

    def panel_channel(self, panel_id: str) -> PanelSurfaceChannel | None:
        """Return the active `PanelSurfaceChannel` for a supervised `rune_app` panel."""
        with self._thread_lock:
            child = self._children.get(panel_id)
            return child.channel if child is not None else None

    def _spawn_child_unlocked(self, record: PanelRecord) -> None:
        if record.launch_command is None:
            return
        _ensure_private_dir(self._logs_dir)
        short_hash = _sha256_hex(record.panel_id.encode("utf-8"))[0:_SHORT_ID_LEN]
        log_path = self._logs_dir / f"{short_hash}.log"

        nonce = generate_panel_nonce()
        channel: PanelSurfaceChannel | None = None
        port: int | None = None
        endpoint: str | None = None

        if record.kind == "rune_app":
            channel = PanelSurfaceChannel(
                panel_id=record.panel_id,
                # An outside agent's program may write in the folder of its frame file, so it has its own.
                state_dir=self.state_dir if self._programs is None else self.state_dir / "launched" / short_hash,
                nonce=nonce,
                width=record.width,
                height=record.height,
            )
            channel.send_visibility_changed(record.visibility)
        elif record.kind == "local_app":
            port = _allocate_loopback_port()
            endpoint = f"http://127.0.0.1:{port}"

        env = build_scrubbed_panel_env(
            panel_id=record.panel_id,
            panel_kind=record.kind,
            nonce=nonce,
            mux_sock=channel.sock_path if channel is not None else None,
            shm_path=channel.shm_path if channel is not None else None,
            port=port,
            base_env=None if self._programs is None else {},
        )
        if self._programs is not None:
            self._propose_child_unlocked(record, self._programs, channel, nonce, env)
            return

        cwd = record.cwd or (str(self.workspace) if self.workspace is not None else str(self.state_dir))
        log_flags = (
            os.O_CREAT
            | os.O_WRONLY
            | os.O_APPEND
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            log_fd = os.open(log_path, log_flags, 0o600)
        except OSError as exc:
            if channel is not None:
                channel.close()
            if exc.errno == errno.ELOOP:
                raise PanelMuxError(
                    f"panel log path must not be a symlink: {log_path}",
                    code="panel_registry_symlink_refused",
                ) from exc
            raise PanelMuxError(f"failed to open panel log {log_path}: {exc}") from exc
        os.fchmod(log_fd, 0o600)
        log_file = os.fdopen(log_fd, "ab")
        try:
            proc = subprocess.Popen(
                list(record.launch_command),
                env=env,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            log_file.close()
            if channel is not None:
                channel.close()
            raise PanelLaunchError(
                f"failed to launch supervised {record.kind} panel {record.panel_id!r}: {exc}",
                panel_id=record.panel_id,
            ) from exc

        self._children[record.panel_id] = _LiveChild(
            proc=proc, log_file=log_file, channel=channel
        )
        self._nonces[record.panel_id] = nonce
        record.pid = proc.pid
        record.last_pid = proc.pid
        record.exit_code = None
        record.crashed_at = None
        record.port = port
        record.endpoint = endpoint
        record.mux_sock = str(channel.sock_path) if channel is not None else None
        record.shm_path = str(channel.shm_path) if channel is not None else None
        record.nonce_sha256 = _sha256_hex(nonce.encode("utf-8"))

    def _propose_child_unlocked(self, record: PanelRecord, programs: PanelPrograms,
                                channel: PanelSurfaceChannel | None, nonce: str, env: Mapping[str, str]) -> None:
        port = env.get("SYNTH_PANEL_PORT")
        surface = Surface(None if channel is None else channel.sock_path, None if channel is None else channel.shm_path,
                          None if port is None else int(port))
        # Linux gives a program without the network its own loopback, which its panel cannot reach.
        network = Network.ON if surface.port is not None and sys.platform == "linux" else Network.OFF
        try:
            program = programs.propose(
                panel_id=record.panel_id, title=record.title, kind=record.kind, program=record.launch_command or (),
                snapshot=record.snap_command, environment=env, surface=surface, network=network,
            )
        except (PanelCardRefused, ProposalRefused) as refused:
            if channel is not None:
                channel.close()
            raise PanelLaunchError(str(refused), code=str(refused.code), panel_id=record.panel_id) from refused
        self._children[record.panel_id] = _LiveChild(proc=program, log_file=None, channel=channel)
        self._nonces[record.panel_id] = nonce
        record.launch = program.launch()
        record.output = str(program.output)
        record.status = record.launch["state"]
        record.port = surface.port
        record.endpoint = None if surface.port is None else f"http://127.0.0.1:{surface.port}"
        record.mux_sock = str(channel.sock_path) if channel is not None else None
        record.shm_path = str(channel.shm_path) if channel is not None else None
        record.nonce_sha256 = _sha256_hex(nonce.encode("utf-8"))

    def _poll_program_unlocked(self, record: PanelRecord, program: ProposedProgram) -> bool:
        launch, before = program.launch(), (record.launch, record.pid)
        record.pid = program.pid
        record.last_pid = record.pid or record.last_pid
        if (launch, record.pid) == before:
            return False
        record.launch = launch
        record.updated_at = _utc_now()
        if launch["state"] == LaunchState.RUNNING:
            record.status = "stale" if record.stale else "active"
        elif launch["state"] == LaunchState.ENDED:
            record.status, record.exit_code, record.crashed_at = "crashed", program.poll(), record.updated_at
        else:
            record.status = launch["state"]
        return True

    def _asked_before_unlocked(self, record: PanelRecord, program: Sequence[str] | None,
                               snapshot: Sequence[str] | None) -> bool:
        """Whether RECORD already asks for this very program, so that a second call adds no second card.
        A settled request is closed instead, and the caller may ask again."""
        child = self._children.get(record.panel_id)
        if child is None and record.status == LaunchState.EXPIRED:
            record.visibility = "retired"
        if child is None or not isinstance(child.proc, ProposedProgram):
            return False
        if child.proc.settled():
            self._terminate_child_unlocked(record.panel_id)
            record.visibility = "retired"
            return False
        return record.launch_command == program and record.snap_command == snapshot

    def _terminate_child_unlocked(self, panel_id: str, *, remove_files: bool = True) -> None:
        child = self._children.pop(panel_id, None)
        self._nonces.pop(panel_id, None)
        if child is None:
            return
        if child.channel is not None:
            child.channel.send_shutdown()
        proc = child.proc
        if isinstance(proc, ProposedProgram):
            proc.terminate()
            with suppress(subprocess.TimeoutExpired):  # Its own supervisor still stops it.
                proc.wait(self.stop_grace_seconds + LIMITS.research_job_stop_grace_seconds)
            if child.channel is not None and remove_files:
                child.channel.close()
            return
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=self.stop_grace_seconds)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=self.stop_grace_seconds)
                except subprocess.TimeoutExpired:
                    pass
        try:
            child.log_file.close()
        except OSError:
            pass
        if child.channel is not None and remove_files:
            child.channel.close()

    def _poll_record_health_unlocked(self, record: PanelRecord) -> bool:
        """Detect unexpected child exits without raising exceptions to the host."""
        if record.visibility == "retired" or record.status == "retired":
            return False
        changed = False
        child = self._children.get(record.panel_id)
        if child is not None and isinstance(child.proc, ProposedProgram):
            return self._poll_program_unlocked(record, child.proc)
        if child is None and self._programs is not None and record.launch is not None:
            if record.status in {LaunchState.EXPIRED, "crashed"}:
                return False
            self._programs.abandon(record.launch["effect"])
            record.launch = Launch(**{**record.launch, "state": LaunchState.EXPIRED.value})
            record.status, record.pid, record.updated_at = LaunchState.EXPIRED.value, None, _utc_now()
            return True
        if child is not None:
            rc = child.proc.poll()
            if rc is not None:
                record.last_pid = record.pid or child.proc.pid
                record.pid = None
                record.exit_code = int(rc)
                record.status = "crashed"
                record.crashed_at = _utc_now()
                record.updated_at = record.crashed_at
                try:
                    child.log_file.close()
                except OSError:
                    pass
                changed = True
        elif record.pid is not None and not _pid_alive(record.pid):
            record.last_pid = record.pid
            record.pid = None
            record.exit_code = -1 if record.exit_code is None else record.exit_code
            record.status = "crashed"
            record.crashed_at = _utc_now()
            record.updated_at = record.crashed_at
            changed = True
        return changed

    def _check_record_targets_unlocked(self, record: PanelRecord) -> bool:
        if record.visibility == "retired" or record.status == "retired":
            return False
        if not record.evidence_identity:
            return False
        targets = record.evidence_identity.get("target_files")
        if not isinstance(targets, Mapping) or not targets:
            return False
        drifted: list[str] = []
        for target_path, expected_sha in targets.items():
            current_sha = _hash_regular_file_nofollow(Path(target_path))
            if current_sha is None or current_sha != str(expected_sha).lower():
                drifted.append(str(target_path))
        if drifted:
            drifted_sorted = sorted(set(drifted))
            if (
                not record.stale
                or record.invalidated_targets != drifted_sorted
                or record.invalidation_reason != "target_changed"
            ):
                record.stale = True
                record.invalidation_reason = "target_changed"
                record.invalidated_targets = drifted_sorted
                if record.status != "crashed":
                    record.status = "stale"
                record.updated_at = _utc_now()
                return True
        return False

    def register(
        self,
        *,
        panel_id: str,
        title: str,
        kind: PanelKind = "glyph",
        owner_role: str = "visualizer",
        spec: Mapping[str, Any] | None = None,
        launch_command: Sequence[str] | None = None,
        snap_command: Sequence[str] | None = None,
        cwd: str | Path | None = None,
        evidence_identity: Mapping[str, Any] | None = None,
        trust_state: TrustState = "compiled_only",
        read_only_roots: Sequence[str | Path] = (),
        width: int | None = None,
        height: int | None = None,
        allow_privileged_trust: bool = False,
    ) -> dict[str, Any]:
        """Register a panel, enforce `SIDE_PANELS_LIVE_MAX` and trust policy, and spawn child if configured."""
        clean_id = _validate_panel_id(panel_id)
        if not isinstance(title, str) or not title.strip():
            raise PanelInvalidArgumentError("title must be a non-empty string", panel_id=clean_id)
        clean_kind = _validate_kind(kind)
        clean_trust = _validate_trust_state(
            trust_state,
            allow_privileged_trust=allow_privileged_trust,
            panel_id=clean_id,
        )
        clean_cmd = _validate_command(launch_command, label="launch_command")
        clean_snap_cmd = _validate_command(snap_command, label="snap_command")
        if self._programs is not None and clean_snap_cmd is not None and clean_cmd is None:
            raise PanelInvalidArgumentError("snap_command needs launch_command", panel_id=clean_id)
        norm_evidence = _normalize_evidence_identity(
            evidence_identity, workspace=self.workspace
        )
        clean_roots = sorted(
            {str(Path(root).expanduser().resolve()) for root in read_only_roots if str(root).strip()}
        )
        eff_width = _DEFAULT_SURFACE_WIDTH if width is None else int(width)
        eff_height = _DEFAULT_SURFACE_HEIGHT if height is None else int(height)
        if eff_width <= 0 or eff_height <= 0:
            raise PanelInvalidArgumentError(
                "width and height must be positive integers", panel_id=clean_id
            )

        with self._thread_lock, self._state_lock():
            records = self._load_records_unlocked()
            for existing in records.values():
                self._poll_record_health_unlocked(existing)
                if self._lease is not None and not panel_lease.is_held(self.state_dir, existing.server):
                    # Its server has gone, so its name and its place are free.
                    existing.visibility = existing.status = "retired"

            existing_rec = records.get(clean_id)
            if existing_rec is not None and existing_rec.visibility != "retired" and self._asked_before_unlocked(
                existing_rec, clean_cmd, clean_snap_cmd
            ):
                self._save_records_unlocked(records)
                return existing_rec.to_dict()
            if existing_rec is not None and existing_rec.visibility != "retired":
                raise PanelInvalidArgumentError(
                    f"panel {clean_id!r} is already registered and live; use panel_update or panel_retire first",
                    panel_id=clean_id,
                )

            live_count = sum(
                1
                for rec in records.values()
                if rec.visibility != "retired" and rec.status != "retired"
            )
            if live_count >= self.max_live_panels:
                raise PanelLimitExceededError(
                    f"panel_limit_exceeded: {live_count} live panels reached SIDE_PANELS_LIVE_MAX ({self.max_live_panels})",
                    panel_id=clean_id,
                )

            now = _utc_now()
            record = PanelRecord(
                panel_id=clean_id,
                title=title.strip(),
                kind=clean_kind,
                owner_role=str(owner_role).strip() or "visualizer",
                visibility="hidden_warm",
                status="active",
                trust_state=clean_trust,
                spec=dict(spec) if spec is not None else {},
                evidence_identity=norm_evidence,
                read_only_roots=clean_roots,
                launch_command=clean_cmd,
                snap_command=clean_snap_cmd,
                cwd=str(Path(cwd).expanduser().resolve()) if cwd is not None else None,
                width=eff_width,
                height=eff_height,
                created_at=now,
                updated_at=now,
                server=self._server,
            )

            self._spawn_child_unlocked(record)
            self._check_record_targets_unlocked(record)
            records[clean_id] = record
            self._save_records_unlocked(records)
            return record.to_dict()

    def show(
        self,
        panel_id: str,
        *,
        placement: PanelPlacement = "beside_pill",
        bounds: Mapping[str, int] | None = None,
        focus: bool = False,
    ) -> dict[str, Any]:
        """Set panel visibility to `visible` (default `focus=False`) and wake idle-throttled child."""
        clean_id = _validate_panel_id(panel_id)
        clean_placement = _validate_placement(placement)
        clean_bounds: dict[str, int] | None = None
        if bounds is not None:
            if not isinstance(bounds, Mapping):
                raise PanelInvalidArgumentError("bounds must be a mapping of integers", panel_id=clean_id)
            clean_bounds = {}
            for key, val in bounds.items():
                if isinstance(val, bool) or not isinstance(val, int):
                    raise PanelInvalidArgumentError(
                        f"bounds[{key!r}] must be an integer", panel_id=clean_id
                    )
                clean_bounds[str(key)] = val

        with self._thread_lock, self._state_lock():
            records = self._load_records_unlocked()
            record = records.get(clean_id)
            if record is None:
                raise PanelNotFoundError(f"panel {clean_id!r} not found", panel_id=clean_id)
            if record.visibility == "retired" or record.status == "retired":
                raise PanelInvalidArgumentError(
                    f"panel {clean_id!r} is retired and cannot be shown", panel_id=clean_id
                )

            self._poll_record_health_unlocked(record)
            self._check_record_targets_unlocked(record)

            record.visibility = "visible"
            record.server = self._server
            record.asked += 1
            record.placement = clean_placement
            if clean_bounds is not None:
                record.bounds = clean_bounds
                if "width" in clean_bounds and clean_bounds["width"] > 0:
                    record.width = clean_bounds["width"]
                if "height" in clean_bounds and clean_bounds["height"] > 0:
                    record.height = clean_bounds["height"]
            record.focus = bool(focus)
            record.updated_at = _utc_now()

            child = self._children.get(clean_id)
            if child is not None and child.channel is not None:
                child.channel.send_visibility_changed("visible", idle_throttle=False)
                if (
                    clean_bounds is not None
                    and clean_bounds.get("width", 0) > 0
                    and clean_bounds.get("height", 0) > 0
                ):
                    child.channel.send_resize(clean_bounds["width"], clean_bounds["height"])

            self._save_records_unlocked(records)
            return record.to_dict()

    def hide(self, panel_id: str, *, minimized: bool = False) -> dict[str, Any]:
        """Hide panel while keeping its backing process/subscription warm and idle-throttled."""
        clean_id = _validate_panel_id(panel_id)
        target_vis: PanelVisibility = "minimized" if minimized else "hidden_warm"
        with self._thread_lock, self._state_lock():
            records = self._load_records_unlocked()
            record = records.get(clean_id)
            if record is None:
                raise PanelNotFoundError(f"panel {clean_id!r} not found", panel_id=clean_id)
            if record.visibility == "retired" or record.status == "retired":
                raise PanelInvalidArgumentError(
                    f"panel {clean_id!r} is retired and cannot be hidden", panel_id=clean_id
                )

            self._poll_record_health_unlocked(record)
            self._check_record_targets_unlocked(record)

            record.visibility = target_vis
            record.asked += 1
            record.focus = False
            record.updated_at = _utc_now()

            child = self._children.get(clean_id)
            if child is not None and child.channel is not None:
                child.channel.send_visibility_changed(target_vis, idle_throttle=True)

            self._save_records_unlocked(records)
            return record.to_dict()

    def update(
        self,
        panel_id: str,
        *,
        title: str | None = None,
        spec: Mapping[str, Any] | None = None,
        cursor: str | None = None,
        payload: Mapping[str, Any] | None = None,
        evidence_identity: Mapping[str, Any] | None = None,
        trust_state: TrustState | None = None,
        allow_privileged_trust: bool = False,
    ) -> dict[str, Any]:
        """Update panel metadata, view spec, payload, trust state, or bound evidence digests."""
        clean_id = _validate_panel_id(panel_id)
        if trust_state is not None:
            _validate_trust_state(
                trust_state,
                allow_privileged_trust=allow_privileged_trust,
                panel_id=clean_id,
            )
        norm_evidence = (
            _normalize_evidence_identity(evidence_identity, workspace=self.workspace)
            if evidence_identity is not None
            else None
        )

        with self._thread_lock, self._state_lock():
            records = self._load_records_unlocked()
            record = records.get(clean_id)
            if record is None:
                raise PanelNotFoundError(f"panel {clean_id!r} not found", panel_id=clean_id)
            if record.visibility == "retired" or record.status == "retired":
                raise PanelInvalidArgumentError(
                    f"panel {clean_id!r} is retired and cannot be updated", panel_id=clean_id
                )

            self._poll_record_health_unlocked(record)

            if title is not None:
                if not isinstance(title, str) or not title.strip():
                    raise PanelInvalidArgumentError(
                        "title must be a non-empty string", panel_id=clean_id
                    )
                record.title = title.strip()
            if spec is not None:
                record.spec = dict(spec)
            if cursor is not None:
                record.cursor = str(cursor)
            if payload is not None:
                record.payload = dict(payload)
            if trust_state is not None:
                record.trust_state = trust_state
            if norm_evidence is not None:
                record.evidence_identity = norm_evidence
                # Clear prior invalidation before re-checking against disk.
                record.stale = False
                record.invalidation_reason = None
                record.invalidated_targets = []
                if record.status == "stale":
                    record.status = "active"

            self._check_record_targets_unlocked(record)
            record.updated_at = _utc_now()

            child = self._children.get(clean_id)
            if child is not None and child.channel is not None:
                child.channel.send_state_update(
                    {
                        "spec": _redact_value(record.spec),
                        "cursor": record.cursor,
                        "payload": _redact_value(record.payload),
                        "stale": record.stale,
                    }
                )

            self._save_records_unlocked(records)
            return record.to_dict()

    def send_input(
        self,
        panel_id: str,
        *,
        event_type: str,
        x: float | None = None,
        y: float | None = None,
        key: str | None = None,
        button: str | int | None = None,
        text: str | None = None,
    ) -> dict[str, Any]:
        """Forward a typed interactive input event (`pointer_down`, `key_down`, etc.) over UDS to a live `rune_app` child."""
        clean_id = _validate_panel_id(panel_id)
        if not isinstance(event_type, str) or not event_type.strip():
            raise PanelInvalidArgumentError(
                "event_type must be a non-empty string", panel_id=clean_id
            )
        clean_event_type = event_type.strip()
        if clean_event_type not in PANEL_INPUT_EVENT_TYPES:
            raise PanelInvalidArgumentError(
                f"event_type must be one of {sorted(PANEL_INPUT_EVENT_TYPES)}, got {clean_event_type!r}",
                panel_id=clean_id,
            )

        input_payload: dict[str, Any] = {"event_type": clean_event_type}
        for coord_name, coord_val in (("x", x), ("y", y)):
            if coord_val is not None:
                if isinstance(coord_val, bool) or not isinstance(coord_val, (int, float)):
                    raise PanelInvalidArgumentError(
                        f"{coord_name} must be a finite number", panel_id=clean_id
                    )
                if not math.isfinite(float(coord_val)):
                    raise PanelInvalidArgumentError(
                        f"{coord_name} must be a finite number", panel_id=clean_id
                    )
                input_payload[coord_name] = coord_val

        if key is not None:
            if not isinstance(key, str) or not key or "\x00" in key:
                raise PanelInvalidArgumentError(
                    "key must be a non-empty string without NUL bytes", panel_id=clean_id
                )
            input_payload["key"] = key

        if button is not None:
            if isinstance(button, bool) or not isinstance(button, (str, int)):
                raise PanelInvalidArgumentError(
                    "button must be a string or integer", panel_id=clean_id
                )
            if isinstance(button, str) and (not button.strip() or "\x00" in button):
                raise PanelInvalidArgumentError(
                    "button must be a non-empty string without NUL bytes", panel_id=clean_id
                )
            input_payload["button"] = button.strip() if isinstance(button, str) else button

        if text is not None:
            if not isinstance(text, str) or "\x00" in text:
                raise PanelInvalidArgumentError(
                    "text must be a string without NUL bytes", panel_id=clean_id
                )
            input_payload["text"] = text

        with self._thread_lock, self._state_lock():
            records = self._load_records_unlocked()
            record = records.get(clean_id)
            if record is None:
                raise PanelNotFoundError(f"panel {clean_id!r} not found", panel_id=clean_id)

            dirty = self._poll_record_health_unlocked(record)
            if dirty:
                self._save_records_unlocked(records)

            if record.visibility == "retired" or record.status == "retired":
                raise PanelInvalidArgumentError(
                    f"panel {clean_id!r} is retired and cannot receive input",
                    panel_id=clean_id,
                )
            if record.status == "crashed":
                raise PanelProtocolError(
                    f"panel {clean_id!r} is crashed and cannot receive input",
                    panel_id=clean_id,
                )
            if record.kind != "rune_app":
                raise PanelInvalidArgumentError(
                    f"panel {clean_id!r} kind {record.kind!r} does not support UDS input forwarding",
                    panel_id=clean_id,
                )

            child = self._children.get(clean_id)
            if child is None or child.channel is None or child.proc.poll() is not None:
                if self._poll_record_health_unlocked(record):
                    self._save_records_unlocked(records)
                raise PanelProtocolError(
                    f"panel {clean_id!r} has no running rune_app UDS channel",
                    panel_id=clean_id,
                )

            delivered = child.channel.send_input(input_payload)
            return {
                "ok": True,
                "delivered": delivered,
                "panel_id": clean_id,
                "event_type": clean_event_type,
                "payload": _redact_value(input_payload),
                "sent_at": _utc_now(),
            }

    def invalidate_target(
        self,
        target_path: str | Path,
        *,
        new_sha256: str | None = None,
        reason: str = "target_changed",
    ) -> list[str]:
        """Invalidate every live panel bound to ``target_path`` whose digest no longer matches."""
        canonical = _canonical_target_path(target_path, self.workspace)
        clean_new_sha = new_sha256.strip().lower() if isinstance(new_sha256, str) else None
        invalidated: list[str] = []

        with self._thread_lock, self._state_lock():
            records = self._load_records_unlocked()
            dirty = False
            for pid, record in records.items():
                if record.visibility == "retired" or record.status == "retired":
                    continue
                if not record.evidence_identity:
                    continue
                target_files = record.evidence_identity.get("target_files")
                if not isinstance(target_files, Mapping) or canonical not in target_files:
                    continue
                bound_sha = str(target_files[canonical]).lower()
                if clean_new_sha is not None and clean_new_sha == bound_sha:
                    continue
                record.stale = True
                record.invalidation_reason = reason
                if canonical not in record.invalidated_targets:
                    record.invalidated_targets = sorted(
                        {*record.invalidated_targets, canonical}
                    )
                if record.status != "crashed":
                    record.status = "stale"
                record.updated_at = _utc_now()
                invalidated.append(pid)
                dirty = True
            if dirty:
                self._save_records_unlocked(records)
        return sorted(invalidated)

    def poll_panel(self, panel_id: str) -> dict[str, Any]:
        """Poll child process health and target freshness for ``panel_id`` without raising on crash."""
        clean_id = _validate_panel_id(panel_id)
        with self._thread_lock, self._state_lock():
            records = self._load_records_unlocked()
            record = records.get(clean_id)
            if record is None:
                raise PanelNotFoundError(f"panel {clean_id!r} not found", panel_id=clean_id)
            changed = self._poll_record_health_unlocked(record)
            changed = self._check_record_targets_unlocked(record) or changed
            if changed:
                self._save_records_unlocked(records)
            return record.to_dict()

    def list_panels(self, *, include_retired: bool = False) -> list[dict[str, Any]]:
        """List registered panels after polling health and target freshness."""
        with self._thread_lock, self._state_lock():
            records = self._load_records_unlocked()
            dirty = False
            for record in records.values():
                dirty = self._poll_record_health_unlocked(record) or dirty
                dirty = self._check_record_targets_unlocked(record) or dirty
            if dirty:
                self._save_records_unlocked(records)
            return [
                records[pid].to_dict()
                for pid in sorted(records)
                if include_retired or records[pid].visibility != "retired"
            ]

    def restart(self, panel_id: str) -> dict[str, Any]:
        """Cleanly restart a crashed or running supervised panel child."""
        clean_id = _validate_panel_id(panel_id)
        with self._thread_lock, self._state_lock():
            records = self._load_records_unlocked()
            record = records.get(clean_id)
            if record is None:
                raise PanelNotFoundError(f"panel {clean_id!r} not found", panel_id=clean_id)
            if record.visibility == "retired" or record.status == "retired":
                raise PanelInvalidArgumentError(
                    f"panel {clean_id!r} is retired and cannot be restarted",
                    panel_id=clean_id,
                )
            self._terminate_child_unlocked(clean_id, remove_files=True)
            if record.launch_command is not None:
                self._spawn_child_unlocked(record)
            record.restart_count += 1
            record.exit_code = None
            record.crashed_at = None
            if record.launch is None:
                record.status = "stale" if record.stale else "active"
            self._check_record_targets_unlocked(record)
            record.updated_at = _utc_now()
            self._save_records_unlocked(records)
            return record.to_dict()

    def _describe_snapshot_png(self, png_path: Path) -> dict[str, Any]:
        os.chmod(png_path, 0o600)
        reader = ScopedRootReader(
            approved_roots=[ReadOnlyRoot("panel_snapshots", self._snapshots_dir)],
            allowed_tools={"describe_local_png"},
        )
        try:
            descriptor = reader.describe_local_png("panel_snapshots", png_path.name)
        except ScopedReadError as exc:
            raise PanelProtocolError(
                f"snapshot PNG descriptor failed: {exc}",
            ) from exc
        return descriptor.to_dict()

    def snapshot(
        self,
        panel_id: str,
        *,
        snap_command: Sequence[str] | None = None,
        include_png: bool = True,
    ) -> dict[str, Any]:
        """Capture redacted panel state plus bounded local PNG descriptor (`derived_local_descriptor=True`)."""
        clean_id = _validate_panel_id(panel_id)
        override_snap_cmd = _validate_command(snap_command, label="snap_command")

        with self._thread_lock, self._state_lock():
            records = self._load_records_unlocked()
            record = records.get(clean_id)
            if record is None:
                raise PanelNotFoundError(f"panel {clean_id!r} not found", panel_id=clean_id)

            dirty = self._poll_record_health_unlocked(record)
            dirty = self._check_record_targets_unlocked(record) or dirty
            if dirty:
                self._save_records_unlocked(records)

            child = self._children.get(clean_id)
            child_state: dict[str, Any] = {}
            frame_seq: int | None = None
            png_descriptor: dict[str, Any] | None = None
            snapshot_png_path: str | None = None
            screenshot_sha256: str | None = None
            source_mode: str | None = None

            if child is not None and child.channel is not None:
                child.channel.send_snapshot_request()
                child.channel._snapshot_event.wait(
                    timeout=LIMITS.daemon_connect_retry_seconds
                )
                with child.channel._lock:
                    child_state = dict(child.channel.child_state)

            if include_png:
                _ensure_private_dir(self._snapshots_dir)
                short_hash = _sha256_hex(clean_id.encode("utf-8"))[0:_SHORT_ID_LEN]
                png_path = self._snapshots_dir / f"{short_hash}.png"

                effective_snap = override_snap_cmd or record.snap_command
                if (
                    record.kind == "rune_app"
                    and (record.launch is None or record.launch["state"] == LaunchState.RUNNING)
                    and record.status != "crashed"
                    and record.visibility != "retired"
                    and record.shm_path is not None
                    and Path(record.shm_path).is_file()
                ):
                    try:
                        frame = read_shm_bgra_frame(record.shm_path)
                    except PanelProtocolError:
                        frame = None
                        if (
                            child is not None
                            and child.channel is not None
                            and child.channel.wait_for_frame(min_seq=1, timeout=LIMITS.panel_mux_first_frame_seconds)
                        ):
                            try:
                                frame = read_shm_bgra_frame(record.shm_path)
                            except PanelProtocolError:
                                frame = None
                    if frame is not None:
                        png_bytes = encode_bgra_to_png(
                            frame.width,
                            frame.height,
                            frame.bgra,
                            stride=frame.stride,
                            text_metadata={
                                "panel_id": record.panel_id,
                                "panel_kind": record.kind,
                                "frame_seq": str(frame.seq),
                            },
                        )
                        _atomic_write_bytes(png_path, png_bytes)
                        png_descriptor = self._describe_snapshot_png(png_path)
                        snapshot_png_path = str(png_path)
                        screenshot_sha256 = _sha256_hex(png_bytes)
                        source_mode = "rune_shm_raw"
                        frame_seq = frame.seq
                elif self._programs is not None:
                    if child is not None and isinstance(child.proc, ProposedProgram) and record.status in {"active", "stale"}:
                        try:
                            picture = child.proc.snapshot(self._snapshots_dir)
                        except ProposalRefused as refused:
                            raise PanelLaunchError(str(refused), code=refused.code, panel_id=clean_id) from refused
                        if picture is not None:
                            _atomic_write_bytes(png_path, picture)
                            png_descriptor = self._describe_snapshot_png(png_path)
                            snapshot_png_path = str(png_path)
                            screenshot_sha256 = _sha256_hex(picture)
                            source_mode = "snap_command_png"
                elif effective_snap is not None and record.status != "crashed":
                    nonce = self._nonces.get(clean_id) or generate_panel_nonce()
                    env = build_scrubbed_panel_env(
                        panel_id=record.panel_id,
                        panel_kind=record.kind,
                        nonce=nonce,
                        port=record.port,
                    )
                    cwd = record.cwd or (
                        str(self.workspace)
                        if self.workspace is not None
                        else str(self.state_dir)
                    )
                    cmd = [*effective_snap, "--snap", str(png_path)]
                    try:
                        completed = subprocess.run(
                            cmd,
                            env=env,
                            cwd=cwd,
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            timeout=LIMITS.panel_forward_ready_seconds,
                            check=False,
                        )
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        raise PanelLaunchError(
                            f"--snap command failed for panel {clean_id!r}: {exc}",
                            panel_id=clean_id,
                        ) from exc
                    if completed.returncode == 0 and png_path.is_file():
                        png_descriptor = self._describe_snapshot_png(png_path)
                        snapshot_png_path = str(png_path)
                        screenshot_sha256 = str(png_descriptor.get("source_sha256") or "") or _hash_regular_file_nofollow(png_path)
                        source_mode = "snap_command_png"

                if snapshot_png_path is None:
                    from .panel_screenshot import capture_panel_screenshot

                    shot = capture_panel_screenshot(
                        self.state_dir,
                        record,
                        child_state=child_state,
                        composite_header=True,
                    )
                    snapshot_png_path = shot.path
                    screenshot_sha256 = shot.sha256
                    png_descriptor = shot.descriptor
                    source_mode = shot.source_mode

            return {
                "panel": record.to_dict(),
                "status": record.status,
                "visibility": record.visibility,
                "trust_state": record.trust_state,
                "stale": record.stale,
                "invalidation_reason": record.invalidation_reason,
                "invalidated_targets": list(record.invalidated_targets),
                "state": _redact_value(
                    {
                        "spec": record.spec,
                        "cursor": record.cursor,
                        "payload": record.payload,
                        "child_state": child_state,
                    }
                ),
                "frame_seq": frame_seq,
                "snapshot_png_path": snapshot_png_path,
                "screenshot_path": snapshot_png_path,
                "screenshot_sha256": screenshot_sha256,
                "source_mode": source_mode,
                "png_descriptor": png_descriptor,
                "snapshot_at": _utc_now(),
            }

    def retire(self, panel_id: str) -> dict[str, Any]:
        """Deterministically terminate child process, remove UDS/SHM artifacts, and mark panel retired."""
        clean_id = _validate_panel_id(panel_id)
        with self._thread_lock, self._state_lock():
            records = self._load_records_unlocked()
            record = records.get(clean_id)
            if record is None:
                raise PanelNotFoundError(f"panel {clean_id!r} not found", panel_id=clean_id)

            old_sock = record.mux_sock
            old_shm = record.shm_path
            old_pid = record.pid

            self._terminate_child_unlocked(clean_id, remove_files=True)

            # Also clean up detached child PID if manager was rehydrated across process restarts.
            if old_pid is not None and _pid_alive(old_pid):
                try:
                    os.kill(old_pid, signal.SIGTERM)
                except OSError:
                    pass
                deadline = time.monotonic() + self.stop_grace_seconds
                while time.monotonic() < deadline and _pid_alive(old_pid):
                    time.sleep(LIMITS.daemon_connect_retry_seconds)
                if _pid_alive(old_pid):
                    try:
                        os.kill(old_pid, signal.SIGKILL)
                    except OSError:
                        pass

            if old_sock:
                sock_p = Path(old_sock)
                sock_p.unlink(missing_ok=True)
                if sock_p.parent.name.startswith("spmux-"):
                    try:
                        if sock_p.parent.exists() and not any(sock_p.parent.iterdir()):
                            sock_p.parent.rmdir()
                    except OSError:
                        pass
            if old_shm:
                Path(old_shm).unlink(missing_ok=True)

            short_hash = _sha256_hex(clean_id.encode("utf-8"))[0:_SHORT_ID_LEN]
            (self._snapshots_dir / f"{short_hash}.png").unlink(missing_ok=True)

            now = _utc_now()
            record.visibility = "retired"
            record.status = "retired"
            record.focus = False
            record.last_pid = record.pid or record.last_pid
            record.pid = None
            record.mux_sock = None
            record.shm_path = None
            record.retired_at = record.retired_at or now
            record.updated_at = now
            self._save_records_unlocked(records)
            return record.to_dict()

    def close_all(self) -> None:
        """Deterministically terminate all child processes owned by this manager instance."""
        with self._thread_lock:
            panel_ids = list(self._children.keys())
            for pid in panel_ids:
                self._terminate_child_unlocked(pid, remove_files=True)
        if self._lease is not None:
            self._lease.release()
        # Clean up any empty external temp socket dirs left behind.
        short_dir = _short_socket_directory(self.state_dir)
        if short_dir.exists():
            try:
                if not any(short_dir.iterdir()):
                    short_dir.rmdir()
            except OSError:
                pass
        if self._snapshots_dir.exists() and not any(self._snapshots_dir.iterdir()):
            shutil.rmtree(self._snapshots_dir, ignore_errors=True)
