"""Visible marking of approval-card text: every byte that will be written is shown."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from enum import Enum
from types import MappingProxyType
from typing import Final, NamedTuple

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
    MALFORMED_MCP = "malformed_mcp"
    MALFORMED_PROFILE_DIFF = "malformed_profile_diff"
    MALFORMED_MONITOR_PROBE = "malformed_monitor_probe"
    MALFORMED_SWARM = "malformed_swarm"
    MALFORMED_AUTOMATION = "malformed_automation"
    MALFORMED_SECURITY = "malformed_security"
    MALFORMED_OUTSIDE_WRITE = "malformed_outside_write"


class FaultWords(NamedTuple):
    """What a card that cannot be read says: WHAT is wrong with it, and the WAY ON a person has."""

    what: str
    way_on: str


_ASK_AGAIN: Final = "Deny it, then ask the agent again"
FAULT_WORDS: Final[Mapping[CardFault, FaultWords]] = MappingProxyType({
    CardFault.UNKNOWN_PHASE: FaultWords("its state is new to this version", "Update Synth Code or deny it"),
    CardFault.MALFORMED_DIGEST: FaultWords("it cannot be told from another request", _ASK_AGAIN),
    CardFault.MALFORMED_CONTENT: FaultWords("its new text is missing", _ASK_AGAIN),
    CardFault.MALFORMED_BEFORE: FaultWords("the text it replaces is missing", _ASK_AGAIN),
    CardFault.MALFORMED_NAME: FaultWords("its file name is missing", _ASK_AGAIN),
    CardFault.MALFORMED_SOURCE: FaultWords("what asked for it is missing", _ASK_AGAIN),
    CardFault.MALFORMED_MCP: FaultWords("the connected tool request is incomplete", _ASK_AGAIN),
    CardFault.MALFORMED_PROFILE_DIFF: FaultWords("its agent settings are not complete", _ASK_AGAIN),
    CardFault.MALFORMED_MONITOR_PROBE: FaultWords("its check is not complete", _ASK_AGAIN),
    CardFault.MALFORMED_SWARM: FaultWords("it does not say who pays or how much", _ASK_AGAIN),
    CardFault.MALFORMED_AUTOMATION: FaultWords("its automation is not complete", _ASK_AGAIN),
    CardFault.MALFORMED_SECURITY: FaultWords("its security change is not complete", _ASK_AGAIN),
    CardFault.MALFORMED_OUTSIDE_WRITE: FaultWords("what it would send is not complete", _ASK_AGAIN),
})


def local_clock(at: str | None) -> str:
    """A journal timestamp as the owner's clock time: `1:40 PM` today, `Dec 18 1:40 PM` before."""
    if not at:
        return ""
    try:
        moment = datetime.fromisoformat(at)
    except ValueError:
        return ""
    if moment.tzinfo is None:
        return ""
    local = moment.astimezone()
    clock = local.strftime("%I:%M %p").lstrip("0")
    return clock if local.date() == datetime.now().astimezone().date() else f"{local.strftime('%b %d')} {clock}"
