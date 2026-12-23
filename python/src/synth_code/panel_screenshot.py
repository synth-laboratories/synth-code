"""Headless PNG status-card rasterizer and unified screenshot pipeline for dynamic panels.

Produces crisp, secret-redacted PNG screenshots for EVERY panel kind (`glyph`,
`local_app`, `rune_app`, `terminal`) using strictly the Python standard library
(zero Pillow, Playwright, Chrome, or macOS Screen Recording dependencies).

Priority order in `capture_panel_screenshot`:
1. Live `rune_app` SHM BGRA framebuffer (`read_shm_bgra_frame`), optionally
   composited under a crisp unspoofable host provenance header bar showing the
   panel title, kind, visibility dot, and trust/stale badge.
2. Fresh host-captured PNG: explicit `host_png_path`, auto-discovered live
   `synth.mac-pill-screenshots.v1` `index.json` capture (`source_mode="mac_pill_live"`),
   or child `--snap` PNG in `panel_host_captures`, validated for regular non-symlink
   file, containment, SHA-256 integrity, freshness, PNG magic, IHDR bounds, and
   `<= max_bytes`.
3. Headless `render_panel_status_png(...)` dark-themed (`#14161A`) status card
   showing unspoofable host provenance, trust state badge, bound file digests,
   metrics/witness rows, progress bars, sparkline/bar strip, and crash banner.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import re
import stat
import struct
import time
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from .labels import said_words
from .limits import LIMITS
from .panel_mux_runner import (
    PanelInvalidArgumentError,
    PanelMuxError,
    PanelProtocolError,
    PanelRecord,
    PanelSurfaceFrame,
    is_sensitive_env_key,
    read_shm_bgra_frame,
)
from .redact import redact
from .scoped_root_reader import ReadOnlyRoot, ScopedReadError, ScopedRootReader

__all__ = [
    "DEFAULT_CARD_HEIGHT",
    "DEFAULT_CARD_WIDTH",
    "DEFAULT_LIVE_HOST_MAX_AGE_SECONDS",
    "DEFAULT_MAX_SCREENSHOT_BYTES",
    "DEFAULT_OVERVIEW_HEIGHT",
    "DEFAULT_OVERVIEW_WIDTH",
    "MAC_PILL_SCREENSHOTS_SCHEMA",
    "MAX_RENDER_HEIGHT",
    "MAX_RENDER_WIDTH",
    "MIN_RENDER_HEIGHT",
    "MIN_RENDER_WIDTH",
    "PNG_MAGIC",
    "PanelScreenshotError",
    "PanelScreenshotResult",
    "capture_multiplexer_overview_screenshot",
    "capture_panel_screenshot",
    "composite_header_on_bgra",
    "discover_live_host_screenshot",
    "render_multiplexer_overview_png",
    "render_panel_status_png",
    "validate_png_bytes",
]

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MAC_PILL_SCREENSHOTS_SCHEMA = "synth.mac-pill-screenshots.v1"
DEFAULT_LIVE_HOST_MAX_AGE_SECONDS = LIMITS.panel_host_age_seconds
DEFAULT_CARD_WIDTH = LIMITS.panel_card_width_px
DEFAULT_CARD_HEIGHT = LIMITS.panel_card_height_px
DEFAULT_OVERVIEW_WIDTH = LIMITS.panel_overview_width_px
DEFAULT_OVERVIEW_HEIGHT = LIMITS.panel_overview_height_px
MIN_RENDER_WIDTH = LIMITS.panel_render_width_min_px
MIN_RENDER_HEIGHT = LIMITS.panel_render_height_min_px
MAX_RENDER_WIDTH = LIMITS.panel_render_width_max_px
MAX_RENDER_HEIGHT = LIMITS.panel_render_height_max_px
DEFAULT_MAX_SCREENSHOT_BYTES = LIMITS.panel_image_bytes  # 512 KiB
_MAX_INDEX_JSON_BYTES = LIMITS.panel_index_bytes  # 1 MiB cap for index.json
_MAX_FUTURE_CLOCK_SKEW_MS = LIMITS.panel_clock_skew_ms
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_RGBA_CHANNELS = 4
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SENSITIVE_EXTRA_KEYS = frozenset(
    {
        "authorization",
        "bearer",
        "cookie",
        "nonce",
        "passphrase",
        "private_key",
    }
)

Color = tuple[int, int, int, int]

# Dark-theme Mac Pill aesthetic palette (`#14161A` base).
_BG_CANVAS: Color = (20, 22, 26, 255)  # #14161A
_BG_CARD: Color = (28, 32, 38, 255)  # #1C2026
_BG_HEADER: Color = (24, 28, 34, 255)  # #181C22
_BG_WELL: Color = (34, 39, 48, 255)  # #222730
_BG_FOOTER: Color = (22, 25, 31, 255)  # #16191F
_BORDER_SUBTLE: Color = (48, 55, 68, 255)  # #303744
_BORDER_STRONG: Color = (68, 78, 96, 255)  # #444E60
_TEXT_PRIMARY: Color = (243, 245, 248, 255)  # #F3F5F8
_TEXT_SECONDARY: Color = (164, 173, 188, 255)  # #A4ADBC
_TEXT_MUTED: Color = (112, 122, 138, 255)  # #707A8A

_COLOR_GREEN: Color = (46, 204, 113, 255)
_COLOR_AMBER: Color = (245, 166, 35, 255)
_COLOR_RED: Color = (248, 81, 73, 255)
_COLOR_GRAY: Color = (139, 148, 158, 255)
_COLOR_BLUE: Color = (78, 154, 248, 255)
_COLOR_PURPLE: Color = (180, 110, 250, 255)
_COLOR_EMERALD: Color = (16, 185, 129, 255)
_COLOR_TEAL: Color = (45, 212, 191, 255)

_KIND_STYLES: dict[str, tuple[str, Color, Color, Color]] = {
    # kind -> (label, fill, border, text)
    "glyph": ("GLYPH", (24, 44, 74, 255), (56, 139, 253, 255), (198, 224, 255, 255)),
    "local_app": ("LOCAL APP", (18, 54, 52, 255), (45, 212, 191, 255), (200, 252, 246, 255)),
    "rune_app": ("RUNE APP", (50, 26, 74, 255), (168, 85, 247, 255), (235, 214, 255, 255)),
    "terminal": ("TERMINAL", (38, 46, 58, 255), (148, 163, 184, 255), (226, 232, 240, 255)),
}

_TRUST_STYLES: dict[str, tuple[str, Color, Color, Color]] = {
    # trust_state -> (label, fill, border, text)
    "compiled_only": (
        "COMPILED ONLY",
        (88, 58, 14, 255),
        _COLOR_AMBER,
        (255, 234, 188, 255),
    ),
    "semantically_verified": (
        "VERIFIED",
        (18, 76, 42, 255),
        _COLOR_GREEN,
        (210, 252, 228, 255),
    ),
    "provisional_understanding": (
        "PROVISIONAL",
        (20, 54, 102, 255),
        _COLOR_BLUE,
        (214, 236, 255, 255),
    ),
    "timed_credit": (
        "TIMED CREDIT",
        (68, 28, 104, 255),
        _COLOR_PURPLE,
        (240, 220, 255, 255),
    ),
    "human_approved": (
        "APPROVED",
        (10, 82, 64, 255),
        _COLOR_EMERALD,
        (209, 250, 238, 255),
    ),
}

_STALE_STYLE: tuple[str, Color, Color, Color] = (
    "STALE · RE-CHECK",
    (118, 22, 28, 255),
    _COLOR_RED,
    (255, 226, 226, 255),
)

_CRASH_BANNER_FILL: Color = (104, 20, 24, 255)
_CRASH_BANNER_BORDER: Color = (248, 81, 73, 255)
_STALE_BANNER_FILL: Color = (94, 28, 22, 255)
_STALE_BANNER_BORDER: Color = (248, 113, 113, 255)


# ---------------------------------------------------------------- errors & result


class PanelScreenshotError(PanelMuxError):
    """Raised when capturing or validating a panel screenshot fails."""

    code: str = "panel_screenshot_error"


@dataclass(frozen=True, slots=True)
class PanelScreenshotResult:
    """Result of capturing a single panel or multiplexer overview PNG screenshot."""

    path: str
    sha256: str
    width: int
    height: int
    byte_size: int
    source_mode: str
    base64_png: str
    status_summary: dict[str, Any]
    descriptor: dict[str, Any]

    def to_dict(self, *, include_base64: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "screenshot_path": self.path,
            "screenshot_sha256": self.sha256,
            "width": self.width,
            "height": self.height,
            "byte_size": self.byte_size,
            "source_mode": self.source_mode,
            "status_summary": dict(self.status_summary),
            "derived_local_descriptor": dict(self.descriptor),
        }
        if include_base64:
            payload["base64_png"] = self.base64_png
        return payload


# ---------------------------------------------------------------- 5x7 bitmap font

# Crisp 5x7 ASCII bitmap font (7 rows, 5-bit mask per row: bit 4 is leftmost pixel).
_FONT_5X7: dict[str, tuple[int, int, int, int, int, int, int]] = {
    " ": (0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00),
    "!": (0x04, 0x04, 0x04, 0x04, 0x04, 0x00, 0x04),
    '"': (0x0A, 0x0A, 0x00, 0x00, 0x00, 0x00, 0x00),
    "#": (0x0A, 0x1F, 0x0A, 0x0A, 0x1F, 0x0A, 0x00),
    "$": (0x04, 0x0F, 0x14, 0x0E, 0x05, 0x1E, 0x04),
    "%": (0x18, 0x19, 0x02, 0x04, 0x08, 0x13, 0x03),
    "&": (0x0C, 0x12, 0x14, 0x08, 0x15, 0x12, 0x0D),
    "'": (0x04, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00),
    "(": (0x02, 0x04, 0x08, 0x08, 0x08, 0x04, 0x02),
    ")": (0x08, 0x04, 0x02, 0x02, 0x02, 0x04, 0x08),
    "*": (0x00, 0x04, 0x15, 0x0E, 0x15, 0x04, 0x00),
    "+": (0x00, 0x04, 0x04, 0x1F, 0x04, 0x04, 0x00),
    ",": (0x00, 0x00, 0x00, 0x00, 0x00, 0x04, 0x08),
    "-": (0x00, 0x00, 0x00, 0x1F, 0x00, 0x00, 0x00),
    ".": (0x00, 0x00, 0x00, 0x00, 0x00, 0x0C, 0x0C),
    "/": (0x01, 0x01, 0x02, 0x04, 0x08, 0x10, 0x10),
    "0": (0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E),
    "1": (0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "2": (0x0E, 0x11, 0x01, 0x06, 0x08, 0x10, 0x1F),
    "3": (0x1E, 0x01, 0x01, 0x0E, 0x01, 0x01, 0x1E),
    "4": (0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02),
    "5": (0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E),
    "6": (0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E),
    "7": (0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08),
    "8": (0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E),
    "9": (0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C),
    ":": (0x00, 0x0C, 0x0C, 0x00, 0x0C, 0x0C, 0x00),
    ";": (0x00, 0x0C, 0x0C, 0x00, 0x0C, 0x04, 0x08),
    "<": (0x02, 0x04, 0x08, 0x10, 0x08, 0x04, 0x02),
    "=": (0x00, 0x00, 0x1F, 0x00, 0x1F, 0x00, 0x00),
    ">": (0x08, 0x04, 0x02, 0x01, 0x02, 0x04, 0x08),
    "?": (0x0E, 0x11, 0x01, 0x06, 0x04, 0x00, 0x04),
    "@": (0x0E, 0x11, 0x17, 0x15, 0x17, 0x10, 0x0E),
    "A": (0x0E, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),
    "B": (0x1E, 0x11, 0x11, 0x1E, 0x11, 0x11, 0x1E),
    "C": (0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E),
    "D": (0x1E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x1E),
    "E": (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F),
    "F": (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10),
    "G": (0x0E, 0x11, 0x10, 0x17, 0x11, 0x11, 0x0F),
    "H": (0x11, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),
    "I": (0x0E, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "J": (0x07, 0x02, 0x02, 0x02, 0x12, 0x12, 0x0C),
    "K": (0x11, 0x12, 0x14, 0x18, 0x14, 0x12, 0x11),
    "L": (0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F),
    "M": (0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11),
    "N": (0x11, 0x19, 0x15, 0x13, 0x11, 0x11, 0x11),
    "O": (0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),
    "P": (0x1E, 0x11, 0x11, 0x1E, 0x10, 0x10, 0x10),
    "Q": (0x0E, 0x11, 0x11, 0x11, 0x15, 0x12, 0x0D),
    "R": (0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11),
    "S": (0x0F, 0x10, 0x10, 0x0E, 0x01, 0x01, 0x1E),
    "T": (0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04),
    "U": (0x11, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),
    "V": (0x11, 0x11, 0x11, 0x11, 0x11, 0x0A, 0x04),
    "W": (0x11, 0x11, 0x11, 0x15, 0x15, 0x1B, 0x11),
    "X": (0x11, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x11),
    "Y": (0x11, 0x11, 0x0A, 0x04, 0x04, 0x04, 0x04),
    "Z": (0x1F, 0x01, 0x02, 0x04, 0x08, 0x10, 0x1F),
    "[": (0x0E, 0x08, 0x08, 0x08, 0x08, 0x08, 0x0E),
    "\\": (0x10, 0x10, 0x08, 0x04, 0x02, 0x01, 0x01),
    "]": (0x0E, 0x02, 0x02, 0x02, 0x02, 0x02, 0x0E),
    "^": (0x04, 0x0A, 0x11, 0x00, 0x00, 0x00, 0x00),
    "_": (0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x1F),
    "`": (0x08, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00),
    "a": (0x00, 0x00, 0x0E, 0x01, 0x0F, 0x11, 0x0F),
    "b": (0x10, 0x10, 0x1E, 0x11, 0x11, 0x11, 0x1E),
    "c": (0x00, 0x00, 0x0E, 0x10, 0x10, 0x11, 0x0E),
    "d": (0x01, 0x01, 0x0F, 0x11, 0x11, 0x11, 0x0F),
    "e": (0x00, 0x00, 0x0E, 0x11, 0x1F, 0x10, 0x0E),
    "f": (0x06, 0x08, 0x1C, 0x08, 0x08, 0x08, 0x08),
    "g": (0x00, 0x00, 0x0F, 0x11, 0x0F, 0x01, 0x0E),
    "h": (0x10, 0x10, 0x1E, 0x11, 0x11, 0x11, 0x11),
    "i": (0x04, 0x00, 0x0C, 0x04, 0x04, 0x04, 0x0E),
    "j": (0x02, 0x00, 0x06, 0x02, 0x02, 0x12, 0x0C),
    "k": (0x10, 0x10, 0x12, 0x14, 0x18, 0x14, 0x12),
    "l": (0x0C, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "m": (0x00, 0x00, 0x1A, 0x15, 0x15, 0x11, 0x11),
    "n": (0x00, 0x00, 0x1E, 0x11, 0x11, 0x11, 0x11),
    "o": (0x00, 0x00, 0x0E, 0x11, 0x11, 0x11, 0x0E),
    "p": (0x00, 0x00, 0x1E, 0x11, 0x1E, 0x10, 0x10),
    "q": (0x00, 0x00, 0x0F, 0x11, 0x0F, 0x01, 0x01),
    "r": (0x00, 0x00, 0x16, 0x19, 0x10, 0x10, 0x10),
    "s": (0x00, 0x00, 0x0F, 0x10, 0x0E, 0x01, 0x1E),
    "t": (0x08, 0x08, 0x1C, 0x08, 0x08, 0x09, 0x06),
    "u": (0x00, 0x00, 0x11, 0x11, 0x11, 0x13, 0x0D),
    "v": (0x00, 0x00, 0x11, 0x11, 0x11, 0x0A, 0x04),
    "w": (0x00, 0x00, 0x11, 0x11, 0x15, 0x15, 0x0A),
    "x": (0x00, 0x00, 0x11, 0x0A, 0x04, 0x0A, 0x11),
    "y": (0x00, 0x00, 0x11, 0x11, 0x0F, 0x01, 0x0E),
    "z": (0x00, 0x00, 0x1F, 0x02, 0x04, 0x08, 0x1F),
    "{": (0x02, 0x04, 0x04, 0x08, 0x04, 0x04, 0x02),
    "|": (0x04, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04),
    "}": (0x08, 0x04, 0x04, 0x02, 0x04, 0x04, 0x08),
    "~": (0x00, 0x00, 0x08, 0x15, 0x02, 0x00, 0x00),
    # Status glyphs used in provenance pills and headers.
    "\u00b7": (0x00, 0x00, 0x00, 0x0C, 0x0C, 0x00, 0x00),  # ·
    "\u25cf": (0x00, 0x0E, 0x1F, 0x1F, 0x1F, 0x0E, 0x00),  # ●
    "\u25c9": (0x0E, 0x11, 0x15, 0x15, 0x15, 0x11, 0x0E),  # ◉
    "\u2715": (0x00, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x00),  # ✕
    "\u25cc": (0x0A, 0x11, 0x00, 0x11, 0x00, 0x11, 0x0A),  # ◌
}
_FALLBACK_GLYPH: tuple[int, int, int, int, int, int, int] = (
    0x1F,
    0x11,
    0x15,
    0x11,
    0x15,
    0x11,
    0x1F,
)


# ---------------------------------------------------------------- redaction & helpers


_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_MAX_SCRUB_TEXT_CHARS = LIMITS.feedback_message_bytes_max
_MAX_PNG_TEXT_KEY_BYTES = 79
_MAX_PNG_TEXT_VAL_BYTES = LIMITS.panel_metadata_bytes


def _strip_terminal_controls(text: str) -> str:
    """Strip ANSI escape sequences and C0/C1 control characters from rendered text."""
    no_ansi = _ANSI_ESCAPE_RE.sub("", text)
    no_ctrl = _CONTROL_CHAR_RE.sub("", no_ansi)
    return no_ctrl.replace("\r", " ").replace("\n", " ").replace("\t", " ")


def _scrub_text(value: object, *, max_chars: int = _MAX_SCRUB_TEXT_CHARS) -> str:
    """Redact secrets and strip ANSI/control chars from ``value`` before a pixel is drawn."""
    raw = str(value)
    if len(raw) > max_chars:
        raw = raw[:max_chars]
    sanitized = _strip_terminal_controls(raw)
    cleaned, _ = redact(sanitized)
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars]
    return cleaned


def _is_sensitive_key(key: str) -> bool:
    lower = key.strip().lower()
    if lower in _SENSITIVE_EXTRA_KEYS:
        return True
    return is_sensitive_env_key(key)


def _scrub_structure(value: Any) -> Any:
    if isinstance(value, str):
        return _scrub_text(value)
    if isinstance(value, Mapping):
        scrubbed: dict[str, Any] = {}
        for key, item in value.items():
            key_str = _scrub_text(key)
            if _is_sensitive_key(key_str):
                scrubbed[key_str] = "[REDACTED:credential_assignment]"
            else:
                scrubbed[key_str] = _scrub_structure(item)
        return scrubbed
    if isinstance(value, list):
        return [_scrub_structure(item) for item in value]
    if isinstance(value, tuple):
        return [_scrub_structure(item) for item in value]
    return value


def _clamp_dimensions(width: int, height: int) -> tuple[int, int]:
    if isinstance(width, bool) or isinstance(height, bool):
        raise PanelInvalidArgumentError("screenshot dimensions must be integers")
    w = max(MIN_RENDER_WIDTH, min(MAX_RENDER_WIDTH, int(width)))
    h = max(MIN_RENDER_HEIGHT, min(MAX_RENDER_HEIGHT, int(height)))
    return w, h


def _ensure_private_dir(path: Path) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = os.lstat(path)
    except OSError as exc:
        raise PanelScreenshotError(f"cannot inspect screenshot directory {path}: {exc}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise PanelScreenshotError(
            f"screenshot directory must be a real non-symlink directory: {path}"
        )
    os.chmod(path, 0o700)


def _atomic_write_0600(path: Path, data: bytes) -> None:
    _ensure_private_dir(path.parent)
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        existing = None
    except OSError as exc:
        raise PanelScreenshotError(f"cannot inspect screenshot output path {path}: {exc}") from exc
    if existing is not None and (
        stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode)
    ):
        raise PanelScreenshotError(
            f"screenshot output path must be a regular non-symlink file: {path}"
        )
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


def _safe_panel_stem(panel_id: str) -> str:
    cleaned = _SAFE_FILENAME_RE.sub("_", panel_id).strip("._-")
    if not cleaned:
        cleaned = "panel"
    digest = hashlib.sha256(panel_id.encode("utf-8")).hexdigest()[:8]
    if len(cleaned) > 40:
        cleaned = cleaned[:LIMITS.panel_slug_chars].rstrip("._-")
    return f"{cleaned}_{digest}"


def _next_screenshot_seq(screenshots_dir: Path, prefix: str) -> int:
    highest = 0
    if screenshots_dir.is_dir():
        marker = f"{prefix}_"
        for entry in screenshots_dir.iterdir():
            name = entry.name
            if not name.startswith(marker) or not name.endswith(".png"):
                continue
            mid = name[len(marker) : -4]
            if mid.isdigit():
                highest = max(highest, int(mid))
    return highest + 1


def _panel_to_dict(panel: Mapping[str, Any] | PanelRecord) -> dict[str, Any]:
    raw = panel.to_dict() if isinstance(panel, PanelRecord) else dict(panel)
    return _scrub_structure(raw)


def _truncate_text(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return text[: max_chars - 3] + "..."


def _png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(chunk_type)
    crc = zlib.crc32(payload, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", crc)


def validate_png_bytes(
    data: bytes,
    *,
    max_bytes: int = DEFAULT_MAX_SCREENSHOT_BYTES,
) -> tuple[int, int]:
    """Validate PNG magic, byte cap, and IHDR chunk; return ``(width, height)``."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 33:
        raise PanelScreenshotError("invalid PNG: file too small")
    if len(data) > max_bytes:
        raise PanelScreenshotError(
            f"PNG size {len(data)} exceeds max_bytes limit {max_bytes}"
        )
    if bytes(data[:8]) != PNG_MAGIC:
        raise PanelScreenshotError("invalid PNG: magic header mismatch")
    ihdr_len = struct.unpack(">I", data[8:12])[0]
    ihdr_type = bytes(data[12:16])
    if ihdr_type != b"IHDR" or ihdr_len != 13 or len(data) < 29:
        raise PanelScreenshotError("invalid PNG: missing or malformed IHDR chunk")
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0 or width > 4096 or height > 4096:
        raise PanelScreenshotError(f"invalid PNG dimensions: {width}x{height}")
    return int(width), int(height)


def _read_regular_file_nofollow(path: Path, *, max_bytes: int) -> bytes | None:
    """Safely read a regular non-symlink file within ``max_bytes`` or return None."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    if st.st_size < 0 or st.st_size > max_bytes:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError:
        return None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_size < 0 or fst.st_size > max_bytes:
            return None
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            part = os.read(fd, min(LIMITS.blob_read_page_bytes, remaining))
            if not part:
                break
            chunks.append(part)
            remaining -= len(part)
        data = b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        return None
    return data


def _read_regular_png_nofollow(
    path: Path,
    *,
    max_bytes: int = DEFAULT_MAX_SCREENSHOT_BYTES,
) -> tuple[bytes, int, int] | None:
    """Safely read a regular non-symlink PNG file within ``max_bytes`` or return None."""
    data = _read_regular_file_nofollow(path, max_bytes=max_bytes)
    if data is None or len(data) < 33:
        return None
    try:
        width, height = validate_png_bytes(data, max_bytes=max_bytes)
    except PanelScreenshotError:
        return None
    return data, width, height


def _resolve_contained_non_symlink(root_dir: Path, raw_path: object) -> Path | None:
    """Resolve ``raw_path`` inside ``root_dir``, rejecting traversal and every symlink."""
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        return None
    try:
        root_stat = os.lstat(root_dir)
    except OSError:
        return None
    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
        return None
    try:
        root_real = root_dir.resolve(strict=True)
    except OSError:
        return None

    parsed = Path(raw_path)
    if ".." in parsed.parts:
        return None

    if parsed.is_absolute():
        try:
            cand_stat = os.lstat(parsed)
        except OSError:
            return None
        if stat.S_ISLNK(cand_stat.st_mode) or not stat.S_ISREG(cand_stat.st_mode):
            return None
        try:
            parent_real = parsed.parent.resolve(strict=True)
        except OSError:
            return None
        if not parent_real.is_relative_to(root_real):
            return None
        rel = (parent_real / parsed.name).relative_to(root_real)
    else:
        rel = parsed

    if not rel.parts or ".." in rel.parts:
        return None

    cur = root_real
    for idx, part in enumerate(rel.parts):
        if part in ("", ".", ".."):
            return None
        cur = cur / part
        try:
            part_stat = os.lstat(cur)
        except OSError:
            return None
        if stat.S_ISLNK(part_stat.st_mode):
            return None
        is_last = idx == len(rel.parts) - 1
        if is_last:
            if not stat.S_ISREG(part_stat.st_mode):
                return None
        elif not stat.S_ISDIR(part_stat.st_mode):
            return None
    return cur


def _extract_epoch_ms(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _discover_live_host_screenshot_entry(
    panel_id: str,
    screenshot_dir: Path | str,
    *,
    max_age_seconds: float = DEFAULT_LIVE_HOST_MAX_AGE_SECONDS,
    max_bytes: int = DEFAULT_MAX_SCREENSHOT_BYTES,
    now_epoch_ms: int | None = None,
) -> tuple[Path, bytes, int, int] | None:
    """Validate and load a fresh ``synth.mac-pill-screenshots.v1`` PNG for ``panel_id``."""
    if not isinstance(panel_id, str) or not panel_id.strip():
        return None
    if isinstance(max_age_seconds, bool) or not isinstance(max_age_seconds, (int, float)):
        return None
    if not math.isfinite(max_age_seconds) or max_age_seconds < 0:
        return None
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        return None
    if max_bytes > LIMITS.image_attachment_bytes_max:
        return None

    dir_path = Path(screenshot_dir)
    try:
        dir_stat = os.lstat(dir_path)
    except OSError:
        return None
    if stat.S_ISLNK(dir_stat.st_mode) or not stat.S_ISDIR(dir_stat.st_mode):
        return None

    index_raw = _read_regular_file_nofollow(
        dir_path / "index.json", max_bytes=_MAX_INDEX_JSON_BYTES
    )
    if index_raw is None:
        return None
    try:
        index_doc = json.loads(index_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(index_doc, Mapping):
        return None
    if index_doc.get("schema") != MAC_PILL_SCREENSHOTS_SCHEMA:
        return None
    raw_receipts = index_doc.get("receipts")
    if not isinstance(raw_receipts, list):
        return None

    now_ms = int(time.time() * 1000) if now_epoch_ms is None else int(now_epoch_ms)
    max_age_ms = float(max_age_seconds) * 1000.0
    index_ts = _extract_epoch_ms(index_doc.get("captured_at_epoch_ms"))

    matching: list[tuple[int, Mapping[str, Any]]] = []
    for entry in raw_receipts:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("panel_id") != panel_id:
            continue
        receipt_ts = _extract_epoch_ms(entry.get("captured_at_epoch_ms"))
        ts = receipt_ts if receipt_ts is not None else index_ts
        if ts is None:
            continue
        matching.append((ts, entry))

    matching.sort(key=lambda item: item[0], reverse=True)

    for ts_ms, receipt in matching:
        age_ms = now_ms - ts_ms
        if age_ms > max_age_ms or age_ms < -_MAX_FUTURE_CLOCK_SKEW_MS:
            continue
        sha_raw = receipt.get("sha256_hex")
        if not isinstance(sha_raw, str) or not _SHA256_HEX_RE.match(sha_raw):
            continue
        png_path = _resolve_contained_non_symlink(dir_path, receipt.get("path"))
        if png_path is None:
            continue
        loaded = _read_regular_png_nofollow(png_path, max_bytes=max_bytes)
        if loaded is None:
            continue
        png_bytes, width, height = loaded
        expected_size = receipt.get("byte_size")
        if expected_size is not None and (
            isinstance(expected_size, bool)
            or not isinstance(expected_size, int)
            or expected_size != len(png_bytes)
        ):
            continue
        actual_sha = hashlib.sha256(png_bytes).hexdigest()
        if not hmac.compare_digest(actual_sha, sha_raw.lower()):
            continue
        return png_path, png_bytes, width, height

    return None


def discover_live_host_screenshot(
    panel_id: str,
    screenshot_dir: Path | str,
    *,
    max_age_seconds: float = DEFAULT_LIVE_HOST_MAX_AGE_SECONDS,
    max_bytes: int = DEFAULT_MAX_SCREENSHOT_BYTES,
    now_epoch_ms: int | None = None,
) -> Path | None:
    """Auto-discover a validated fresh ``synth.mac-pill-screenshots.v1`` PNG for ``panel_id``.

    Reads ``screenshot_dir / "index.json"`` using ``O_NOFOLLOW``, validates the schema,
    ``panel_id``, containment inside ``screenshot_dir``, freshness within ``max_age_seconds``,
    PNG magic + IHDR bounds, ``<= max_bytes``, and exact SHA-256 match against file bytes.
    Returns the validated ``Path`` or ``None`` if absent, stale, or rejected.
    """
    found = _discover_live_host_screenshot_entry(
        panel_id,
        screenshot_dir,
        max_age_seconds=max_age_seconds,
        max_bytes=max_bytes,
        now_epoch_ms=now_epoch_ms,
    )
    return found[0] if found is not None else None


# ---------------------------------------------------------------- RGBA canvas


class _RgbaCanvas:
    """Fast pure-Python RGBA framebuffer with vector primitives and 5x7 bitmap text."""

    __slots__ = ("buf", "height", "stride", "width")

    def __init__(self, width: int, height: int, bg: Color = _BG_CANVAS) -> None:
        self.width = int(width)
        self.height = int(height)
        self.stride = self.width * _RGBA_CHANNELS
        pixel = bytes(bg)
        self.buf = bytearray(pixel * (self.width * self.height))

    def fill_rect(self, x: int, y: int, w: int, h: int, color: Color) -> None:
        if w <= 0 or h <= 0:
            return
        x0 = max(0, x)
        y0 = max(0, y)
        x1 = min(self.width, x + w)
        y1 = min(self.height, y + h)
        if x0 >= x1 or y0 >= y1:
            return
        span_px = x1 - x0
        row_bytes = bytes(color) * span_px
        row_len = span_px * _RGBA_CHANNELS
        buf = self.buf
        stride = self.stride
        x0_off = x0 * _RGBA_CHANNELS
        for row in range(y0, y1):
            start = row * stride + x0_off
            buf[start : start + row_len] = row_bytes

    def stroke_rect(
        self, x: int, y: int, w: int, h: int, color: Color, thickness: int = 1
    ) -> None:
        t = max(1, thickness)
        self.fill_rect(x, y, w, t, color)
        self.fill_rect(x, y + h - t, w, t, color)
        self.fill_rect(x, y, t, h, color)
        self.fill_rect(x + w - t, y, t, h, color)

    def fill_rounded_rect(
        self, x: int, y: int, w: int, h: int, radius: int, color: Color
    ) -> None:
        if w <= 0 or h <= 0:
            return
        r = max(0, min(radius, w // 2, h // 2))
        if r == 0:
            self.fill_rect(x, y, w, h, color)
            return
        # Center vertical band
        self.fill_rect(x, y + r, w, h - 2 * r, color)
        # Top and bottom rounded scanlines
        r_sq = (r + 0.25) * (r + 0.25)
        for dy in range(r):
            dist_y = r - dy - 0.5
            dx = math.floor(math.sqrt(max(0.0, r_sq - dist_y * dist_y)))
            inset = max(0, r - dx)
            span_w = w - 2 * inset
            if span_w > 0:
                self.fill_rect(x + inset, y + dy, span_w, 1, color)
                self.fill_rect(x + inset, y + h - 1 - dy, span_w, 1, color)

    def stroke_rounded_rect(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        radius: int,
        color: Color,
        fill: Color | None = None,
        thickness: int = 1,
    ) -> None:
        self.fill_rounded_rect(x, y, w, h, radius, color)
        inner_t = max(1, thickness)
        if fill is not None and w > 2 * inner_t and h > 2 * inner_t:
            self.fill_rounded_rect(
                x + inner_t,
                y + inner_t,
                w - 2 * inner_t,
                h - 2 * inner_t,
                max(0, radius - inner_t),
                fill,
            )

    def fill_circle(self, cx: int, cy: int, radius: int, color: Color) -> None:
        if radius <= 0:
            return
        r_sq = (radius + 0.3) * (radius + 0.3)
        for dy in range(-radius, radius + 1):
            dx = math.floor(math.sqrt(max(0.0, r_sq - dy * dy)))
            self.fill_rect(cx - dx, cy + dy, 2 * dx + 1, 1, color)

    def draw_line(
        self, x0: int, y0: int, x1: int, y1: int, color: Color, thickness: int = 1
    ) -> None:
        dx = abs(x1 - x0)
        dy = abs(y1 - y0)
        sx = 1 if x0 < x1 else -1
        sy = 1 if y0 < y1 else -1
        err = dx - dy
        half = thickness // 2
        cx, cy = x0, y0
        while True:
            self.fill_rect(cx - half, cy - half, thickness, thickness, color)
            if cx == x1 and cy == y1:
                break
            e2 = 2 * err
            if e2 > -dy:
                err -= dy
                cx += sx
            if e2 < dx:
                err += dx
                cy += sy

    def measure_text(self, text: str, scale: int = 1) -> tuple[int, int]:
        if not text:
            return 0, 7 * scale
        advance = 6 * scale
        return len(text) * advance - scale, 7 * scale

    def draw_text(
        self,
        x: int,
        y: int,
        text: str,
        color: Color,
        *,
        scale: int = 1,
        max_width: int | None = None,
    ) -> int:
        s = max(1, int(scale))
        advance = 6 * s
        rendered = _scrub_text(text)
        effective_width = max_width if max_width is not None else max(0, self.width - x)
        max_chars = max(0, (effective_width + s) // advance)
        rendered = _truncate_text(rendered, max_chars)
        cursor_x = x
        for ch in rendered:
            glyph = _FONT_5X7.get(ch, _FALLBACK_GLYPH)
            for row_idx, row_bits in enumerate(glyph):
                if row_bits == 0:
                    continue
                py = y + row_idx * s
                for col_idx in range(5):
                    if row_bits & (1 << (4 - col_idx)):
                        self.fill_rect(cursor_x + col_idx * s, py, s, s, color)
            cursor_x += advance
        return cursor_x

    def draw_pill(
        self,
        x: int,
        y: int,
        text: str,
        *,
        fill: Color,
        border: Color,
        text_color: Color,
        scale: int = 1,
        pad_x: int = 8,
        pad_y: int = 4,
        dot_color: Color | None = None,
    ) -> tuple[int, int]:
        clean = _scrub_text(text)
        tw, th = self.measure_text(clean, scale=scale)
        dot_space = (10 if scale == 1 else 14) if dot_color is not None else 0
        pill_w = tw + pad_x * 2 + dot_space
        pill_h = th + pad_y * 2
        radius = min(LIMITS.panel_radius_px, pill_h // 2)
        self.stroke_rounded_rect(x, y, pill_w, pill_h, radius, border, fill=fill, thickness=1)
        text_x = x + pad_x
        if dot_color is not None:
            dot_r = 3 if scale == 1 else 4
            self.fill_circle(x + pad_x + dot_r, y + pill_h // 2, dot_r, dot_color)
            text_x += dot_space
        self.draw_text(text_x, y + pad_y, clean, text_color, scale=scale)
        return pill_w, pill_h

    def blit_bgra_scaled(
        self,
        dst_x: int,
        dst_y: int,
        dst_w: int,
        dst_h: int,
        src_w: int,
        src_h: int,
        bgra: bytes | bytearray | memoryview,
        src_stride: int,
    ) -> None:
        """Nearest-neighbor BGRA -> RGBA blit from an SHM surface into this canvas."""
        if dst_w <= 0 or dst_h <= 0 or src_w <= 0 or src_h <= 0:
            return
        view = memoryview(bgra)
        buf = self.buf
        canvas_w = self.width
        canvas_h = self.height
        canvas_stride = self.stride

        # Precompute source X byte offsets for speed.
        x_offsets: list[tuple[int, int]] = []
        for dx in range(dst_w):
            tx = dst_x + dx
            if 0 <= tx < canvas_w:
                sx = (dx * src_w) // dst_w
                x_offsets.append((tx * _RGBA_CHANNELS, sx * _RGBA_CHANNELS))
        if not x_offsets:
            return

        for dy in range(dst_h):
            ty = dst_y + dy
            if ty < 0 or ty >= canvas_h:
                continue
            sy = (dy * src_h) // dst_h
            src_row_base = sy * src_stride
            dst_row_base = ty * canvas_stride
            for dst_px_off, src_px_off in x_offsets:
                s_idx = src_row_base + src_px_off
                d_idx = dst_row_base + dst_px_off
                buf[d_idx] = view[s_idx + 2]  # R
                buf[d_idx + 1] = view[s_idx + 1]  # G
                buf[d_idx + 2] = view[s_idx]  # B
                buf[d_idx + 3] = view[s_idx + 3]  # A

    def to_png(self, *, text_metadata: Mapping[str, str] | None = None) -> bytes:
        raw_rows = bytearray()
        stride = self.stride
        view = memoryview(self.buf)
        for row in range(self.height):
            raw_rows.append(0)  # Filter type 0 (None)
            start = row * stride
            raw_rows.extend(view[start : start + stride])
        ihdr = struct.pack(">IIBBBBB", self.width, self.height, 8, 6, 0, 0, 0)
        parts = [PNG_MAGIC, _png_chunk(b"IHDR", ihdr)]
        if text_metadata:
            for raw_key, raw_val in sorted(text_metadata.items()):
                clean_key = _scrub_text(raw_key, max_chars=_MAX_PNG_TEXT_KEY_BYTES).strip()
                clean_val = _scrub_text(raw_val, max_chars=_MAX_PNG_TEXT_VAL_BYTES)
                key_b = bytes(
                    b
                    for b in clean_key.encode("latin-1", errors="ignore")
                    if 0x20 <= b <= 0x7E
                )[:_MAX_PNG_TEXT_KEY_BYTES].strip()
                val_b = bytes(
                    b
                    for b in clean_val.encode("latin-1", errors="ignore")
                    if b != 0 and (b >= 0x20 or b == 0x0A)
                )[:_MAX_PNG_TEXT_VAL_BYTES]
                if key_b:
                    parts.append(_png_chunk(b"tEXt", key_b + b"\x00" + val_b))
        parts.append(_png_chunk(b"IDAT", zlib.compress(bytes(raw_rows), level=6)))
        parts.append(_png_chunk(b"IEND", b""))
        return b"".join(parts)


# ---------------------------------------------------------------- visual styling helpers


def _visibility_badge_spec(panel: Mapping[str, Any]) -> tuple[str, Color, Color, Color]:
    """Return (label, dot_color, fill, border) for visibility/crash status."""
    status = str(panel.get("status") or "active")
    visibility = str(panel.get("visibility") or "hidden_warm")
    if status == "crashed":
        return ("CRASHED", _COLOR_RED, (92, 22, 26, 255), _COLOR_RED)
    if visibility == "retired" or status == "retired":
        return ("RETIRED", _COLOR_GRAY, (42, 46, 54, 255), _COLOR_GRAY)
    if visibility == "visible":
        return ("VISIBLE", _COLOR_GREEN, (18, 62, 38, 255), _COLOR_GREEN)
    if visibility == "minimized":
        return ("MINIMIZED", _COLOR_AMBER, (74, 52, 16, 255), _COLOR_AMBER)
    return ("HIDDEN WARM", _COLOR_AMBER, (74, 52, 16, 255), _COLOR_AMBER)


def _trust_badge_spec(panel: Mapping[str, Any]) -> tuple[str, Color, Color, Color]:
    """Return (label, fill, border, text_color) for the host trust badge."""
    if bool(panel.get("stale")):
        return _STALE_STYLE
    trust = str(panel.get("trust_state") or "compiled_only")
    return _TRUST_STYLES.get(trust, _TRUST_STYLES["compiled_only"])


def _accent_color_for_panel(panel: Mapping[str, Any]) -> Color:
    if str(panel.get("status") or "") == "crashed":
        return _COLOR_RED
    if bool(panel.get("stale")):
        return _COLOR_RED
    trust = str(panel.get("trust_state") or "compiled_only")
    return _TRUST_STYLES.get(trust, _TRUST_STYLES["compiled_only"])[2]


def _extract_numeric_series(panel: Mapping[str, Any], child_state: Mapping[str, Any] | None) -> tuple[str, list[float]] | None:
    """Look for a finite numeric series in payload/spec/child_state for sparkline rendering."""
    candidates: list[Mapping[str, Any]] = []
    for source in (panel.get("payload"), panel.get("spec"), child_state):
        if isinstance(source, Mapping):
            candidates.append(source)
    preferred_keys = ("sparkline", "series", "scores", "values", "history", "trend")
    for mapping in candidates:
        for key in preferred_keys:
            val = mapping.get(key)
            if isinstance(val, list) and len(val) >= 2:
                nums = [
                    float(item)
                    for item in val
                    if isinstance(item, (int, float))
                    and not isinstance(item, bool)
                    and math.isfinite(float(item))
                ]
                if len(nums) >= 2:
                    return (_scrub_text(key), nums[:LIMITS.panel_history_points])
    return None


def _extract_progress_fraction(panel: Mapping[str, Any], child_state: Mapping[str, Any] | None) -> tuple[str, float] | None:
    """Look for a normalized progress or pass-rate metric in payload/spec/child_state."""
    for source in (panel.get("payload"), panel.get("spec"), child_state):
        if not isinstance(source, Mapping):
            continue
        for key in ("progress", "completion", "pass_rate", "ratio", "score"):
            val = source.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
                num = float(val)
                if 0.0 <= num <= 1.0:
                    return (_scrub_text(key), num)
                if 1.0 < num <= 100.0:
                    return (_scrub_text(key), num / 100.0)
    return None


def _collect_metric_rows(
    panel: Mapping[str, Any],
    child_state: Mapping[str, Any] | None,
    *,
    max_rows: int = 7,
) -> list[tuple[str, str]]:
    """Collect scrubbed key-value witness/metric rows from spec, payload, and child_state."""
    rows: list[tuple[str, str]] = []
    seen_keys: set[str] = set()
    skip_keys = {"sparkline", "series", "scores", "values", "history", "trend"}

    def _add(prefix: str, source: Any) -> None:
        if not isinstance(source, Mapping):
            return
        for raw_k, raw_v in sorted(source.items(), key=lambda item: str(item[0])):
            if len(rows) >= max_rows:
                return
            k_str = _scrub_text(raw_k)
            if k_str.lower() in skip_keys:
                continue
            label = f"{prefix}.{k_str}" if prefix else k_str
            if label in seen_keys:
                continue
            seen_keys.add(label)
            if _is_sensitive_key(k_str):
                val_str = "[REDACTED:credential_assignment]"
            elif isinstance(raw_v, (dict, list)):
                val_str = _scrub_text(repr(raw_v))
            else:
                val_str = _scrub_text(raw_v)
            rows.append((label, val_str))

    _add("", panel.get("payload"))
    _add("spec", panel.get("spec"))
    if child_state:
        _add("live", child_state)
    return rows


# ---------------------------------------------------------------- provenance header bar


def _draw_provenance_header(
    canvas: _RgbaCanvas,
    panel: Mapping[str, Any],
    *,
    x: int,
    y: int,
    width: int,
    height: int,
    extra_badge: str | None = None,
) -> None:
    """Draw the unspoofable host provenance header bar (title, kind, visibility, trust badge)."""
    accent = _accent_color_for_panel(panel)
    canvas.fill_rect(x, y, width, height, _BG_HEADER)
    canvas.fill_rect(x, y, 4, height, accent)
    canvas.fill_rect(x, y + height - 1, width, 1, _BORDER_SUBTLE)

    # Right-side badges (laid out right-to-left so they never collide with title).
    right_x = x + width - 12
    pill_y = y + 8

    # 1. Trust / Stale badge (rightmost, highest visual salience!)
    trust_label, trust_fill, trust_border, trust_fg = _trust_badge_spec(panel)
    trust_tw, _ = canvas.measure_text(trust_label, scale=1)
    trust_w = trust_tw + 16
    right_x -= trust_w
    canvas.draw_pill(
        right_x,
        pill_y,
        trust_label,
        fill=trust_fill,
        border=trust_border,
        text_color=trust_fg,
        scale=1,
        pad_x=8,
        pad_y=4,
    )

    # 2. Visibility indicator dot + pill
    vis_label, vis_dot, vis_fill, vis_border = _visibility_badge_spec(panel)
    vis_tw, _ = canvas.measure_text(vis_label, scale=1)
    vis_w = vis_tw + 16 + 10
    right_x -= vis_w + 6
    if right_x > x + 120:
        canvas.draw_pill(
            right_x,
            pill_y,
            vis_label,
            fill=vis_fill,
            border=vis_border,
            text_color=_TEXT_PRIMARY,
            scale=1,
            pad_x=8,
            pad_y=4,
            dot_color=vis_dot,
        )

    # 3. Kind pill (`GLYPH` / `LOCAL APP` / `RUNE APP` / `TERMINAL`)
    kind = str(panel.get("kind") or "glyph")
    kind_label, kind_fill, kind_border, kind_fg = _KIND_STYLES.get(
        kind, _KIND_STYLES["glyph"]
    )
    kind_tw, _ = canvas.measure_text(kind_label, scale=1)
    kind_w = kind_tw + 16
    if right_x - (kind_w + 6) > x + 150:
        right_x -= kind_w + 6
        canvas.draw_pill(
            right_x,
            pill_y,
            kind_label,
            fill=kind_fill,
            border=kind_border,
            text_color=kind_fg,
            scale=1,
            pad_x=8,
            pad_y=4,
        )

    # Left-side title & subline
    title_max_w = max(LIMITS.panel_title_min_px, right_x - (x + 14) - 8)
    title = _scrub_text(panel.get("title") or panel.get("panel_id") or "Untitled Panel")
    title_scale = 2 if height >= 54 else 1
    canvas.draw_text(
        x + 14,
        y + (8 if title_scale == 2 else 10),
        title,
        _TEXT_PRIMARY,
        scale=title_scale,
        max_width=title_max_w,
    )

    panel_id = _scrub_text(panel.get("panel_id") or "")
    owner_role = _scrub_text(panel.get("owner_role") or "visualizer")
    placement = _scrub_text(panel.get("placement") or "beside_pill")
    sub_parts = [f"id:{panel_id}", f"role:{owner_role}", placement]
    if extra_badge:
        sub_parts.append(_scrub_text(extra_badge))
    subline = " · ".join(sub_parts)
    sub_y = y + (32 if height >= 54 else 24)
    canvas.draw_text(
        x + 14,
        sub_y,
        subline,
        _TEXT_SECONDARY,
        scale=1,
        max_width=width - 28,
    )


# ---------------------------------------------------------------- card rasterizer


def render_panel_status_png(
    panel: Mapping[str, Any] | PanelRecord,
    *,
    width: int = DEFAULT_CARD_WIDTH,
    height: int = DEFAULT_CARD_HEIGHT,
    child_state: Mapping[str, Any] | None = None,
    text_metadata: Mapping[str, str] | None = None,
) -> bytes:
    """Render a crisp dark-themed (`#14161A`) PNG status card for any panel kind."""
    w, h = _clamp_dimensions(width, height)
    clean_panel = _panel_to_dict(panel)
    clean_child = _scrub_structure(child_state) if isinstance(child_state, Mapping) else None

    canvas = _RgbaCanvas(w, h, _BG_CANVAS)

    # Outer rounded card container
    pad = 8
    card_x, card_y = pad, pad
    card_w, card_h = w - 2 * pad, h - 2 * pad
    canvas.stroke_rounded_rect(
        card_x,
        card_y,
        card_w,
        card_h,
        10,
        _BORDER_SUBTLE,
        fill=_BG_CARD,
        thickness=1,
    )

    # 1. Host provenance header bar
    header_h = 56
    _draw_provenance_header(
        canvas,
        clean_panel,
        x=card_x + 1,
        y=card_y + 1,
        width=card_w - 2,
        height=header_h,
    )

    cur_y = card_y + header_h + 10
    body_x = card_x + 14
    body_w = card_w - 28
    footer_h = 24
    body_bottom = card_y + card_h - footer_h - 6

    # 2. Crash banner (if status == "crashed")
    status = str(clean_panel.get("status") or "active")
    if status == "crashed":
        exit_code = clean_panel.get("exit_code")
        last_pid = clean_panel.get("last_pid")
        restarts = clean_panel.get("restart_count", 0)
        crash_text = " · ".join(filter(None, (
            "✕ PROCESS CRASHED", exit_code is not None and f"EXIT CODE {exit_code}",
            last_pid is not None and f"LAST PID {last_pid}", f"RESTARTS {restarts}",
        )))
        banner_h = 26
        canvas.stroke_rounded_rect(
            body_x,
            cur_y,
            body_w,
            banner_h,
            6,
            _CRASH_BANNER_BORDER,
            fill=_CRASH_BANNER_FILL,
            thickness=1,
        )
        canvas.draw_text(
            body_x + 10,
            cur_y + 9,
            crash_text,
            (255, 226, 226, 255),
            scale=1,
            max_width=body_w - 20,
        )
        cur_y += banner_h + 8

    # 3. Stale warning banner (if stale == True)
    if bool(clean_panel.get("stale")):
        reason = _scrub_text(clean_panel.get("invalidation_reason") or "target_changed")
        invalidated = clean_panel.get("invalidated_targets") or []
        stale_text = (
            f"! STALE · RE-CHECK REQUIRED · {said_words(reason)}"
            f" · {len(invalidated)} target file(s) drifted"
        )
        banner_h = 26
        canvas.stroke_rounded_rect(
            body_x,
            cur_y,
            body_w,
            banner_h,
            6,
            _STALE_BANNER_BORDER,
            fill=_STALE_BANNER_FILL,
            thickness=1,
        )
        canvas.draw_text(
            body_x + 10,
            cur_y + 9,
            stale_text,
            (255, 232, 228, 255),
            scale=1,
            max_width=body_w - 20,
        )
        cur_y += banner_h + 8

    # 4. Status summary strip
    summary_h = 34
    if cur_y + summary_h <= body_bottom:
        canvas.stroke_rounded_rect(
            body_x,
            cur_y,
            body_w,
            summary_h,
            6,
            _BORDER_SUBTLE,
            fill=_BG_WELL,
            thickness=1,
        )
        trust_raw = str(clean_panel.get("trust_state") or "compiled_only")
        vis_raw = str(clean_panel.get("visibility") or "hidden_warm")
        cursor_val = _scrub_text(clean_panel.get("cursor") or "-")
        pid_val = clean_panel.get("pid")
        endpoint_val = clean_panel.get("endpoint")
        line1 = f"STATUS: {status.upper()}   VISIBILITY: {vis_raw}   TRUST: {trust_raw}"
        line2_parts = [f"CURSOR: {cursor_val}"]
        if pid_val is not None:
            line2_parts.append(f"PID: {pid_val}")
        if endpoint_val:
            line2_parts.append(f"ENDPOINT: {_scrub_text(endpoint_val)}")
        line2 = "   ".join(line2_parts)
        canvas.draw_text(body_x + 10, cur_y + 6, line1, _TEXT_PRIMARY, scale=1, max_width=body_w - 20)
        canvas.draw_text(body_x + 10, cur_y + 20, line2, _TEXT_SECONDARY, scale=1, max_width=body_w - 20)
        cur_y += summary_h + 8

    # 5. Optional sparkline/bar strip reserved at the bottom of the body
    series_info = _extract_numeric_series(clean_panel, clean_child)
    spark_h = 64 if series_info is not None else 0
    content_bottom = body_bottom - (spark_h + 8 if spark_h > 0 else 0)

    # 6. Bound target file digest(s)
    evidence = clean_panel.get("evidence_identity")
    target_files = evidence.get("target_files") if isinstance(evidence, Mapping) else None
    invalidated_set = {str(p) for p in (clean_panel.get("invalidated_targets") or [])}
    if isinstance(target_files, Mapping) and target_files and cur_y + 28 <= content_bottom:
        canvas.draw_text(body_x, cur_y, "BOUND TARGET DIGESTS", _TEXT_MUTED, scale=1)
        cur_y += 12
        for raw_path, raw_sha in sorted(target_files.items())[:LIMITS.panel_target_files]:
            if cur_y + 16 > content_bottom:
                break
            path_str = _scrub_text(raw_path)
            base_name = Path(path_str).name or path_str
            sha_short = _scrub_text(raw_sha)[:16]
            is_drifted = path_str in invalidated_set or str(raw_path) in invalidated_set
            tag_text = "STALE" if is_drifted else "MATCH"
            tag_color = _COLOR_RED if is_drifted else _COLOR_GREEN
            canvas.fill_rect(body_x, cur_y + 2, 6, 6, tag_color)
            row_txt = f"{base_name}  sha256:{sha_short}..  [{tag_text}]"
            canvas.draw_text(
                body_x + 12,
                cur_y + 1,
                row_txt,
                _TEXT_PRIMARY if is_drifted else _TEXT_SECONDARY,
                scale=1,
                max_width=body_w - 14,
            )
            cur_y += 14
        cur_y += 4

    # 7. Optional progress bar
    progress_info = _extract_progress_fraction(clean_panel, clean_child)
    if progress_info is not None and cur_y + 24 <= content_bottom:
        prog_label, frac = progress_info
        pct = round(frac * 100)
        canvas.draw_text(
            body_x,
            cur_y,
            f"{prog_label.upper()}: {pct}%",
            _TEXT_SECONDARY,
            scale=1,
            max_width=body_w,
        )
        bar_y = cur_y + 11
        bar_h = 8
        canvas.fill_rounded_rect(body_x, bar_y, body_w, bar_h, 4, _BG_WELL)
        fill_w = max(LIMITS.panel_fill_min_px, int(body_w * max(0.0, min(1.0, frac))))
        bar_color = _COLOR_RED if bool(clean_panel.get("stale")) else _accent_color_for_panel(clean_panel)
        canvas.fill_rounded_rect(body_x, bar_y, fill_w, bar_h, 4, bar_color)
        cur_y += 26

    # 8. Key-value metrics / witness rows
    metric_rows = _collect_metric_rows(clean_panel, clean_child, max_rows=8)
    if metric_rows and cur_y + 22 <= content_bottom:
        canvas.draw_text(body_x, cur_y, "STATE & WITNESS METRICS", _TEXT_MUTED, scale=1)
        cur_y += 12
        key_col_w = min(LIMITS.panel_key_width_px, body_w // 3)
        val_x = body_x + key_col_w + 10
        val_w = body_w - key_col_w - 10
        for row_idx, (k_label, v_text) in enumerate(metric_rows):
            if cur_y + 14 > content_bottom:
                break
            if row_idx % 2 == 0:
                canvas.fill_rect(body_x, cur_y - 1, body_w, 13, (32, 37, 45, 255))
            canvas.draw_text(body_x + 4, cur_y + 2, k_label, _TEXT_SECONDARY, scale=1, max_width=key_col_w - 6)
            canvas.draw_text(val_x, cur_y + 2, v_text, _TEXT_PRIMARY, scale=1, max_width=val_w - 4)
            cur_y += 14
    elif cur_y + 18 <= content_bottom:
        canvas.draw_text(
            body_x,
            cur_y + 4,
            "No custom payload metrics reported yet.",
            _TEXT_MUTED,
            scale=1,
            max_width=body_w,
        )

    # 9. Sparkline / bar chart strip (if numeric series present)
    if series_info is not None and spark_h > 0:
        series_name, nums = series_info
        spark_y = body_bottom - spark_h
        canvas.stroke_rounded_rect(
            body_x,
            spark_y,
            body_w,
            spark_h,
            6,
            _BORDER_SUBTLE,
            fill=_BG_WELL,
            thickness=1,
        )
        lo = min(nums)
        hi = max(nums)
        span = (hi - lo) if hi > lo else 1.0
        series_hdr = (
            "SERIES"
            if series_name.strip().lower() == "series"
            else f"SERIES {series_name.upper()}"
        )
        header_txt = f"{series_hdr}  n={len(nums)}  min={lo:.2f}  max={hi:.2f}  last={nums[-1]:.2f}"
        canvas.draw_text(body_x + 8, spark_y + 5, header_txt, _TEXT_SECONDARY, scale=1, max_width=body_w - 16)
        plot_x = body_x + 10
        plot_y = spark_y + 18
        plot_w = body_w - 20
        plot_h = spark_h - 24
        canvas.fill_rect(plot_x, plot_y + plot_h - 1, plot_w, 1, _BORDER_STRONG)
        count = len(nums)
        bar_step = max(LIMITS.panel_bar_min_px, plot_w // count)
        bar_w = max(LIMITS.panel_bar_min_px, bar_step - 2)
        bar_color = _COLOR_BLUE if not bool(clean_panel.get("stale")) else _COLOR_RED
        points: list[tuple[int, int]] = []
        for idx, value in enumerate(nums):
            norm = (value - lo) / span
            bh = max(LIMITS.panel_bar_min_px, round(norm * (plot_h - 4)))
            bx = plot_x + idx * bar_step
            by = plot_y + plot_h - 1 - bh
            if bx + bar_w <= plot_x + plot_w:
                canvas.fill_rect(bx, by, bar_w, bh, (40, 82, 136, 255))
                canvas.fill_rect(bx, by, bar_w, 2, bar_color)
                points.append((bx + bar_w // 2, by))
        for i in range(len(points) - 1):
            canvas.draw_line(
                points[i][0],
                points[i][1],
                points[i + 1][0],
                points[i + 1][1],
                _TEXT_PRIMARY,
                thickness=1,
            )

    # 10. Footer provenance line
    footer_y = card_y + card_h - footer_h
    canvas.fill_rect(card_x + 1, footer_y, card_w - 2, footer_h - 1, _BG_FOOTER)
    canvas.fill_rect(card_x + 1, footer_y, card_w - 2, 1, _BORDER_SUBTLE)
    updated_at = _scrub_text(clean_panel.get("updated_at") or "")
    footer_left = "HOST PROVENANCE · SYNTH CODE PANEL MUX"
    canvas.draw_text(body_x, footer_y + 8, footer_left, _TEXT_MUTED, scale=1, max_width=body_w // 2)
    if updated_at:
        utw, _ = canvas.measure_text(updated_at, scale=1)
        canvas.draw_text(
            card_x + card_w - 14 - min(utw, body_w // 2),
            footer_y + 8,
            updated_at,
            _TEXT_MUTED,
            scale=1,
            max_width=body_w // 2,
        )

    meta = {
        "panel_id": str(clean_panel.get("panel_id") or ""),
        "panel_kind": str(clean_panel.get("kind") or "glyph"),
        "status": status,
        "visibility": str(clean_panel.get("visibility") or "hidden_warm"),
        "trust_state": str(clean_panel.get("trust_state") or "compiled_only"),
        "stale": str(bool(clean_panel.get("stale"))).lower(),
        "source_mode": "status_card",
    }
    if text_metadata:
        for k, v in text_metadata.items():
            meta[_scrub_text(k)] = _scrub_text(v)
    return canvas.to_png(text_metadata=meta)


# ---------------------------------------------------------------- live SHM compositing


def composite_header_on_bgra(
    panel: Mapping[str, Any] | PanelRecord,
    frame: PanelSurfaceFrame,
    *,
    max_width: int = MAX_RENDER_WIDTH,
    max_height: int = MAX_RENDER_HEIGHT,
) -> bytes:
    """Composite a crisp host provenance header bar above a live `rune_app` SHM BGRA frame."""
    clean_panel = _panel_to_dict(panel)
    header_h = 44
    max_w = max(LIMITS.panel_overview_min_width_px, min(MAX_RENDER_WIDTH, int(max_width)))
    max_h = max(LIMITS.panel_overview_min_height_px, min(MAX_RENDER_HEIGHT, int(max_height)))

    # Keep small frames (e.g., 16x12 test surfaces) clearly visible below the header,
    # while bounding oversized frames to <= 1280x960.
    viewport_max_h = max_h - header_h
    if frame.width < 480 or frame.height < 180:
        canvas_w = max(LIMITS.panel_overview_min_width_px, min(max_w, frame.width))
        scale = min(canvas_w / frame.width, 240 / frame.height)
        content_w = max(1, min(canvas_w, round(frame.width * scale)))
        content_h = max(LIMITS.panel_content_min_px, min(viewport_max_h, round(frame.height * scale)))
        canvas_h = header_h + content_h
    else:
        scale = min(1.0, max_w / frame.width, viewport_max_h / frame.height)
        content_w = max(1, round(frame.width * scale))
        content_h = max(1, round(frame.height * scale))
        canvas_w = max(LIMITS.panel_overview_min_width_px, content_w)
        canvas_h = header_h + content_h

    canvas = _RgbaCanvas(canvas_w, canvas_h, _BG_CANVAS)
    _draw_provenance_header(
        canvas,
        clean_panel,
        x=0,
        y=0,
        width=canvas_w,
        height=header_h,
        extra_badge=f"LIVE SHM #{frame.seq} {frame.width}x{frame.height}",
    )

    dst_x = (canvas_w - content_w) // 2
    canvas.blit_bgra_scaled(
        dst_x=dst_x,
        dst_y=header_h,
        dst_w=content_w,
        dst_h=content_h,
        src_w=frame.width,
        src_h=frame.height,
        bgra=frame.bgra,
        src_stride=frame.stride,
    )

    # Subtle frame border around the composited viewport
    canvas.stroke_rect(0, 0, canvas_w, canvas_h, _BORDER_SUBTLE, thickness=1)

    meta = {
        "panel_id": str(clean_panel.get("panel_id") or ""),
        "panel_kind": str(clean_panel.get("kind") or "rune_app"),
        "status": str(clean_panel.get("status") or "active"),
        "visibility": str(clean_panel.get("visibility") or "hidden_warm"),
        "trust_state": str(clean_panel.get("trust_state") or "compiled_only"),
        "stale": str(bool(clean_panel.get("stale"))).lower(),
        "frame_seq": str(frame.seq),
        "source_mode": "rune_shm_composited",
    }
    return canvas.to_png(text_metadata=meta)


# ---------------------------------------------------------------- multiplexer overview grid


def render_multiplexer_overview_png(
    panels: Sequence[Mapping[str, Any] | PanelRecord],
    *,
    width: int = DEFAULT_OVERVIEW_WIDTH,
    height: int = DEFAULT_OVERVIEW_HEIGHT,
) -> bytes:
    """Render a single dark-themed grid overview PNG of all registered panels."""
    w, h = _clamp_dimensions(width, height)
    clean_panels = [_panel_to_dict(p) for p in panels]
    canvas = _RgbaCanvas(w, h, _BG_CANVAS)

    # Top multiplexer header bar
    header_h = 52
    canvas.fill_rect(0, 0, w, header_h, _BG_HEADER)
    canvas.fill_rect(0, header_h - 1, w, 1, _BORDER_SUBTLE)
    canvas.draw_text(16, 12, "SYNTH CODE PANEL MULTIPLEXER", _TEXT_PRIMARY, scale=2, max_width=w - 300)

    total = len(clean_panels)
    visible_n = sum(
        1 for p in clean_panels if p.get("visibility") == "visible" and p.get("status") != "crashed"
    )
    warm_n = sum(
        1
        for p in clean_panels
        if p.get("visibility") in {"hidden_warm", "minimized"} and p.get("status") != "crashed"
    )
    crashed_n = sum(1 for p in clean_panels if p.get("status") == "crashed")
    stale_n = sum(1 for p in clean_panels if bool(p.get("stale")))

    summary_line = (
        f"PANELS: {total}  ·  VISIBLE: {visible_n}  ·  WARM: {warm_n}"
        f"  ·  CRASHED: {crashed_n}  ·  STALE: {stale_n}"
    )
    canvas.draw_text(16, 36, summary_line, _TEXT_SECONDARY, scale=1, max_width=w - 32)

    # Right summary pills
    rx = w - 16
    if crashed_n > 0:
        lbl = f"{crashed_n} CRASHED"
        tw, _ = canvas.measure_text(lbl, scale=1)
        rx -= tw + 26
        canvas.draw_pill(
            rx,
            12,
            lbl,
            fill=(92, 22, 26, 255),
            border=_COLOR_RED,
            text_color=(255, 226, 226, 255),
            dot_color=_COLOR_RED,
        )
        rx -= 8
    if stale_n > 0:
        lbl = f"{stale_n} STALE"
        tw, _ = canvas.measure_text(lbl, scale=1)
        rx -= tw + 16
        canvas.draw_pill(
            rx,
            12,
            lbl,
            fill=_STALE_STYLE[1],
            border=_STALE_STYLE[2],
            text_color=_STALE_STYLE[3],
        )
        rx -= 8
    count_lbl = f"{total} REGISTERED"
    ctw, _ = canvas.measure_text(count_lbl, scale=1)
    rx -= ctw + 16
    if rx > 360:
        canvas.draw_pill(
            rx,
            12,
            count_lbl,
            fill=_BG_WELL,
            border=_BORDER_STRONG,
            text_color=_TEXT_PRIMARY,
        )

    grid_x = 16
    grid_y = header_h + 14
    grid_w = w - 32
    grid_h = h - grid_y - 26

    if not clean_panels:
        canvas.stroke_rounded_rect(
            grid_x,
            grid_y,
            grid_w,
            grid_h,
            10,
            _BORDER_SUBTLE,
            fill=_BG_CARD,
            thickness=1,
        )
        msg = "NO DYNAMIC PANELS REGISTERED"
        tw, th = canvas.measure_text(msg, scale=2)
        canvas.draw_text(
            grid_x + max(LIMITS.panel_inset_px, (grid_w - tw) // 2),
            grid_y + max(LIMITS.panel_inset_px, (grid_h - th) // 2),
            msg,
            _TEXT_MUTED,
            scale=2,
            max_width=grid_w - 24,
        )
    else:
        shown_panels = clean_panels[:LIMITS.panel_overview_cards]
        count = len(shown_panels)
        cols = 1 if count == 1 else (2 if count <= 4 else 3)
        rows = (count + cols - 1) // cols
        gap = 12
        tile_w = (grid_w - gap * (cols - 1)) // cols
        tile_h = (grid_h - gap * (rows - 1)) // rows

        for idx, panel in enumerate(shown_panels):
            r = idx // cols
            c = idx % cols
            tx = grid_x + c * (tile_w + gap)
            ty = grid_y + r * (tile_h + gap)
            _draw_overview_tile(canvas, panel, x=tx, y=ty, width=tile_w, height=tile_h)

    # Footer
    footer_y = h - 20
    canvas.draw_text(
        16,
        footer_y + 4,
        "HOST PROVENANCE · SYNTH CODE MULTIPLEXER OVERVIEW",
        _TEXT_MUTED,
        scale=1,
        max_width=w - 32,
    )

    return canvas.to_png(
        text_metadata={
            "source_mode": "multiplexer_overview",
            "panel_count": str(total),
            "crashed_count": str(crashed_n),
            "stale_count": str(stale_n),
        }
    )


def _draw_overview_tile(
    canvas: _RgbaCanvas,
    panel: Mapping[str, Any],
    *,
    x: int,
    y: int,
    width: int,
    height: int,
) -> None:
    accent = _accent_color_for_panel(panel)
    canvas.stroke_rounded_rect(
        x, y, width, height, 8, _BORDER_SUBTLE, fill=_BG_CARD, thickness=1
    )
    # Left status/trust accent bar
    canvas.fill_rect(x + 1, y + 6, 4, max(LIMITS.panel_accent_min_px, height - 12), accent)

    inner_x = x + 12
    inner_w = width - 22
    cur_y = y + 10

    # Title + panel_id
    title = _scrub_text(panel.get("title") or panel.get("panel_id") or "Panel")
    title_scale = 2 if (width >= 400 and height >= 160) else 1
    canvas.draw_text(inner_x, cur_y, title, _TEXT_PRIMARY, scale=title_scale, max_width=inner_w)
    cur_y += 18 if title_scale == 2 else 11

    panel_id = _scrub_text(panel.get("panel_id") or "")
    owner_role = _scrub_text(panel.get("owner_role") or "visualizer")
    canvas.draw_text(
        inner_x,
        cur_y,
        f"id:{panel_id} · {owner_role}",
        _TEXT_SECONDARY,
        scale=1,
        max_width=inner_w,
    )
    cur_y += 14

    # Badges row: kind + visibility + trust/stale
    px = inner_x
    kind = str(panel.get("kind") or "glyph")
    k_lbl, k_fill, k_border, k_fg = _KIND_STYLES.get(kind, _KIND_STYLES["glyph"])
    kw, kh = canvas.draw_pill(
        px, cur_y, k_lbl, fill=k_fill, border=k_border, text_color=k_fg, pad_x=6, pad_y=3
    )
    px += kw + 6

    v_lbl, v_dot, v_fill, v_border = _visibility_badge_spec(panel)
    v_tw, _ = canvas.measure_text(v_lbl, scale=1)
    if px + v_tw + 22 <= x + width - 10:
        vw, _ = canvas.draw_pill(
            px,
            cur_y,
            v_lbl,
            fill=v_fill,
            border=v_border,
            text_color=_TEXT_PRIMARY,
            pad_x=6,
            pad_y=3,
            dot_color=v_dot,
        )
        px += vw + 6

    t_lbl, t_fill, t_border, t_fg = _trust_badge_spec(panel)
    t_tw, _ = canvas.measure_text(t_lbl, scale=1)
    if px + t_tw + 14 <= x + width - 10:
        canvas.draw_pill(
            px, cur_y, t_lbl, fill=t_fill, border=t_border, text_color=t_fg, pad_x=6, pad_y=3
        )
        cur_y += kh + 10
    else:
        cur_y += kh + 6
        if cur_y + 18 <= y + height - 10:
            _, th = canvas.draw_pill(
                inner_x,
                cur_y,
                t_lbl,
                fill=t_fill,
                border=t_border,
                text_color=t_fg,
                pad_x=6,
                pad_y=3,
            )
            cur_y += th + 8

    # Status / crash / stale summary line
    status = str(panel.get("status") or "active")
    if status == "crashed" and cur_y + 14 <= y + height - 8:
        exit_code = panel.get("exit_code")
        canvas.draw_text(
            inner_x,
            cur_y,
            f"✕ CRASHED (exit={exit_code})",
            _COLOR_RED,
            scale=1,
            max_width=inner_w,
        )
        cur_y += 13
    elif bool(panel.get("stale")) and cur_y + 14 <= y + height - 8:
        reason = _scrub_text(panel.get("invalidation_reason") or "target_changed")
        canvas.draw_text(
            inner_x,
            cur_y,
            f"! STALE · {said_words(reason)}",
            _COLOR_RED,
            scale=1,
            max_width=inner_w,
        )
        cur_y += 13

    # Compact metric preview lines
    if cur_y + 12 <= y + height - 8:
        cursor_val = panel.get("cursor")
        if cursor_val:
            canvas.draw_text(
                inner_x,
                cur_y,
                f"cursor: {_scrub_text(cursor_val)}",
                _TEXT_SECONDARY,
                scale=1,
                max_width=inner_w,
            )
            cur_y += 12
        for k_lbl_row, v_val in _collect_metric_rows(panel, None, max_rows=3):
            if cur_y + 12 > y + height - 8:
                break
            canvas.draw_text(
                inner_x,
                cur_y,
                f"{k_lbl_row}: {v_val}",
                _TEXT_MUTED,
                scale=1,
                max_width=inner_w,
            )
            cur_y += 12


# ---------------------------------------------------------------- unified capture pipeline


def _describe_screenshot_png(screenshots_dir: Path, filename: str) -> dict[str, Any]:
    reader = ScopedRootReader(
        approved_roots=[ReadOnlyRoot("panel_screenshots", screenshots_dir)],
        allowed_tools={"describe_local_png"},
    )
    try:
        descriptor = reader.describe_local_png("panel_screenshots", filename)
    except ScopedReadError as exc:
        raise PanelScreenshotError(f"screenshot PNG descriptor failed: {exc}") from exc
    return descriptor.to_dict()


def _persist_and_describe(
    *,
    screenshots_dir: Path,
    file_prefix: str,
    png_bytes: bytes,
    source_mode: str,
    status_summary: dict[str, Any],
    max_bytes: int,
) -> PanelScreenshotResult:
    width, height = validate_png_bytes(png_bytes, max_bytes=max_bytes)
    _ensure_private_dir(screenshots_dir)
    seq = _next_screenshot_seq(screenshots_dir, file_prefix)
    filename = f"{file_prefix}_{seq}.png"
    out_path = screenshots_dir / filename
    _atomic_write_0600(out_path, png_bytes)
    sha256 = hashlib.sha256(png_bytes).hexdigest()
    descriptor = _describe_screenshot_png(screenshots_dir, filename)
    b64 = base64.b64encode(png_bytes).decode("ascii")
    return PanelScreenshotResult(
        path=str(out_path),
        sha256=sha256,
        width=width,
        height=height,
        byte_size=len(png_bytes),
        source_mode=source_mode,
        base64_png=b64,
        status_summary=status_summary,
        descriptor=descriptor,
    )


def _validate_max_bytes(max_bytes: int) -> int:
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise PanelInvalidArgumentError("max_bytes must be a positive integer")
    if max_bytes > LIMITS.image_attachment_bytes_max:
        raise PanelInvalidArgumentError(
            f"max_bytes {max_bytes} exceeds maximum {LIMITS.image_attachment_bytes_max}"
        )
    return int(max_bytes)


def capture_panel_screenshot(
    state_dir: Path | str,
    panel: Mapping[str, Any] | PanelRecord,
    *,
    child_state: Mapping[str, Any] | None = None,
    host_png_path: Path | str | None = None,
    screenshot_dir: Path | str | None = None,
    max_host_age_seconds: float = DEFAULT_LIVE_HOST_MAX_AGE_SECONDS,
    composite_header: bool = True,
    width: int = DEFAULT_CARD_WIDTH,
    height: int = DEFAULT_CARD_HEIGHT,
    max_bytes: int = DEFAULT_MAX_SCREENSHOT_BYTES,
) -> PanelScreenshotResult:
    """Capture a crisp, `0o600`, secret-redacted PNG screenshot for any panel kind.

    Priority order:
    1. Live `rune_app` SHM BGRA framebuffer (`read_shm_bgra_frame`), composited
       under a crisp host provenance header bar (when `composite_header=True`).
    2. Fresh host-captured PNG: explicit `host_png_path`, auto-discovered live
       `synth.mac-pill-screenshots.v1` `index.json` capture (`source_mode="mac_pill_live"`),
       or `panel_host_captures/<safe>.png`, validated for non-symlink regular file,
       containment, SHA-256, freshness, PNG magic, IHDR, and `<= max_bytes`.
    3. Crisp headless `render_panel_status_png(...)` dark-themed card.
    """
    eff_max_bytes = _validate_max_bytes(max_bytes)
    clean_panel = _panel_to_dict(panel)
    panel_id = str(clean_panel.get("panel_id") or "panel")
    kind = str(clean_panel.get("kind") or "glyph")
    status = str(clean_panel.get("status") or "active")
    visibility = str(clean_panel.get("visibility") or "hidden_warm")

    run_dir = Path(state_dir)
    screenshots_dir = run_dir / "panel_screenshots"
    safe_stem = _safe_panel_stem(panel_id)

    png_bytes: bytes | None = None
    source_mode = "status_card"
    frame_seq: int | None = None

    # Priority 1: Live `rune_app` SHM BGRA framebuffer (only when panel is NOT crashed/retired).
    shm_raw = clean_panel.get("shm_path")
    if (
        kind == "rune_app"
        and status != "crashed"
        and visibility != "retired"
        and isinstance(shm_raw, str)
        and shm_raw
        and Path(shm_raw).is_file()
    ):
        try:
            frame = read_shm_bgra_frame(shm_raw)
            frame_seq = frame.seq
            if composite_header:
                candidate_png = composite_header_on_bgra(clean_panel, frame)
                if len(candidate_png) <= eff_max_bytes:
                    png_bytes = candidate_png
                    source_mode = "rune_shm_composited"
            else:
                from .panel_mux_runner import encode_bgra_to_png

                candidate_png = encode_bgra_to_png(
                    frame.width,
                    frame.height,
                    frame.bgra,
                    stride=frame.stride,
                    text_metadata={
                        "panel_id": panel_id,
                        "panel_kind": kind,
                        "frame_seq": str(frame.seq),
                    },
                )
                if len(candidate_png) <= eff_max_bytes:
                    png_bytes = candidate_png
                    source_mode = "rune_shm_raw"
        except PanelProtocolError:
            png_bytes = None

    # Priority 2: Fresh host-captured PNG (explicit `host_png_path`, live
    # `synth.mac-pill-screenshots.v1` index auto-discovery, or `panel_host_captures`).
    if png_bytes is None and status != "crashed" and visibility != "retired":
        if host_png_path is not None:
            loaded = _read_regular_png_nofollow(Path(host_png_path), max_bytes=eff_max_bytes)
            if loaded is not None:
                png_bytes = loaded[0]
                source_mode = "host_png"
        else:
            live_dir = Path(screenshot_dir) if screenshot_dir is not None else screenshots_dir
            live_entry = _discover_live_host_screenshot_entry(
                panel_id,
                live_dir,
                max_age_seconds=max_host_age_seconds,
                max_bytes=eff_max_bytes,
            )
            if live_entry is not None:
                png_bytes = live_entry[1]
                source_mode = "mac_pill_live"

        if png_bytes is None:
            default_host_capture = _resolve_contained_non_symlink(
                run_dir, f"panel_host_captures/{safe_stem}.png"
            )
            if default_host_capture is not None:
                loaded = _read_regular_png_nofollow(
                    default_host_capture, max_bytes=eff_max_bytes
                )
                if loaded is not None:
                    png_bytes = loaded[0]
                    source_mode = "host_png"

    # Priority 3: Crisp headless `render_panel_status_png(...)` status card.
    if png_bytes is None:
        png_bytes = render_panel_status_png(
            clean_panel,
            width=width,
            height=height,
            child_state=child_state,
        )
        source_mode = "status_card"

    status_summary = {
        "panel_id": panel_id,
        "title": clean_panel.get("title"),
        "kind": kind,
        "owner_role": clean_panel.get("owner_role"),
        "visibility": visibility,
        "status": status,
        "trust_state": clean_panel.get("trust_state"),
        "stale": bool(clean_panel.get("stale")),
        "invalidated_reason": clean_panel.get("invalidation_reason"),
        "invalidation_reason": clean_panel.get("invalidation_reason"),
        "invalidated_targets": list(clean_panel.get("invalidated_targets") or []),
        "exit_code": clean_panel.get("exit_code"),
        "frame_seq": frame_seq,
    }
    return _persist_and_describe(
        screenshots_dir=screenshots_dir,
        file_prefix=safe_stem,
        png_bytes=png_bytes,
        source_mode=source_mode,
        status_summary=status_summary,
        max_bytes=eff_max_bytes,
    )


def capture_multiplexer_overview_screenshot(
    state_dir: Path | str,
    panels: Sequence[Mapping[str, Any] | PanelRecord],
    *,
    width: int = DEFAULT_OVERVIEW_WIDTH,
    height: int = DEFAULT_OVERVIEW_HEIGHT,
    max_bytes: int = DEFAULT_MAX_SCREENSHOT_BYTES,
) -> PanelScreenshotResult:
    """Render, persist (`0o600`), and describe a multiplexer overview PNG of all panels."""
    eff_max_bytes = _validate_max_bytes(max_bytes)
    clean_panels = [_panel_to_dict(p) for p in panels]
    png_bytes = render_multiplexer_overview_png(clean_panels, width=width, height=height)
    screenshots_dir = Path(state_dir) / "panel_screenshots"
    any_stale = any(bool(p.get("stale")) for p in clean_panels)
    stale_reason = next(
        (p.get("invalidation_reason") for p in clean_panels if p.get("stale") and p.get("invalidation_reason")),
        "target_changed" if any_stale else None,
    )
    status_summary = {
        "overview": True,
        "panel_count": len(clean_panels),
        "stale": any_stale,
        "invalidated_reason": stale_reason,
        "invalidation_reason": stale_reason,
        "panels": [
            {
                "panel_id": p.get("panel_id"),
                "title": p.get("title"),
                "kind": p.get("kind"),
                "visibility": p.get("visibility"),
                "status": p.get("status"),
                "trust_state": p.get("trust_state"),
                "stale": bool(p.get("stale")),
                "invalidated_reason": p.get("invalidation_reason"),
            }
            for p in clean_panels
        ],
    }
    return _persist_and_describe(
        screenshots_dir=screenshots_dir,
        file_prefix="overview",
        png_bytes=png_bytes,
        source_mode="multiplexer_overview",
        status_summary=status_summary,
        max_bytes=eff_max_bytes,
    )
