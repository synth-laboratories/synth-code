"""Visible marking of approval-card text: every byte that will be written is shown."""

from __future__ import annotations

from enum import Enum

# `cells.sanitize_text` deletes whole escape sequences, payload included: right for transcript
# chrome, wrong for an approval preview, where the owner must see every byte that will be written.
_C0_PICTURES = 0x2400  # U+2400..U+241F: control pictures for 0x00..0x1F
_DEL_PICTURE = "\u2421"


def _mark(ch: str) -> str:
    code = ord(ch)
    if code < 0x20:
        return chr(_C0_PICTURES + code)
    if code == 0x7F:
        return _DEL_PICTURE
    # C1 controls, line/paragraph separators, bidi overrides, zero-width and unassigned code
    # points print in no terminal: name the code point.
    return f"⟨U+{code:04X}⟩"


def visible(text: str) -> str:
    """TEXT with every non-printable character replaced by a visible mark, in order."""
    return "".join(ch if ch.isprintable() else _mark(ch) for ch in text)


def has_hidden(text: str) -> bool:
    """True when TEXT holds a character other than `\\n` that a terminal would not print."""
    return any(not ch.isprintable() for ch in text.replace("\n", ""))


class CardFault(Enum):
    """Why a preview cannot be shown as a decidable card; the card still stays visible."""

    UNKNOWN_PHASE = "unknown_phase"
    MALFORMED_DIGEST = "malformed_digest"
    MALFORMED_CONTENT = "malformed_content"
    MALFORMED_BEFORE = "malformed_before"
    MALFORMED_NAME = "malformed_name"
    MALFORMED_SOURCE = "malformed_source"
    MALFORMED_PROFILE_DIFF = "malformed_profile_diff"
    MALFORMED_MONITOR_PROBE = "malformed_monitor_probe"
