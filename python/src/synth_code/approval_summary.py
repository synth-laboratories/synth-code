"""`/approvals` as a person reads it. The CLI listing (`approvals.format_listing`) keeps the effect
ids and digests that `synth-code approve` takes."""

from __future__ import annotations

import re
from collections.abc import Mapping

from .approvals import MONITOR_PROBE_LABEL, command_run_listing, listing_decision
from .cells import _ANSI_STRIP_RE
from .labels import code_label

__all__ = ["text"]

# Strip C0/DEL/C1 controls (including BS, CR, LF, ESC), Unicode line/paragraph separators,
# and bidi overrides/marks from single-line untrusted strings rendered in `/approvals`.
_OVERLAY_UNSAFE_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]"
)


def _clean_overlay_line(value: str) -> str:
    cleaned = value
    while True:
        stripped = _ANSI_STRIP_RE.sub("", cleaned)
        if stripped == cleaned:
            break
        cleaned = stripped
    cleaned = cleaned.replace("\t", "  ")
    return _OVERLAY_UNSAFE_RE.sub("", cleaned)


def _waiting(item: Mapping) -> str:
    """What the call does and to what."""
    if (probe := item.get("probe")) is not None:
        return f"{MONITOR_PROBE_LABEL} · $ {probe['command']}"
    if (automation := item.get("automation")) is not None:
        return f"Automation · {automation['summary']}"
    if (command := item.get("command")) is not None:
        return command_run_listing(command)
    return f"{code_label(item['tool'])} · {item['path']}"


def text(listing: Mapping) -> str:
    waiting = [f"  {_clean_overlay_line(_waiting(item))}" for item in listing["pending"]]
    allowed = [
        f"  {_clean_overlay_line(grant['line'])} · {_clean_overlay_line(grant['stop'])}"
        for grant in listing.get("grants", ())
    ]
    decided = [f"  {_clean_overlay_line(listing_decision(row))}" for row in listing["decisions"]]
    sections = [[f"Needs you · {len(waiting)}", *waiting] if waiting else ["No approvals waiting"]]
    if allowed:
        sections.append(["Allowed without asking", *allowed])
    if decided:
        sections.append(["Decided", *decided])
    return "\n\n".join("\n".join(section) for section in sections)
