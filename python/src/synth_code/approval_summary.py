"""`/approvals` as a person reads it. The CLI listing (`approvals.format_listing`) keeps the effect
ids and digests that `synth-code approve` takes."""

from __future__ import annotations

from collections.abc import Mapping

from .approvals import MONITOR_PROBE_LABEL, command_run_listing, listing_decision
from .cells import sanitize_text
from .labels import code_label

__all__ = ["text"]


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
    waiting = [f"  {sanitize_text(_waiting(item))}" for item in listing["pending"]]
    allowed = [
        f"  {grant['line']} · /approvals stop{'' if grant['tool'] is None else ' ' + grant['tool']}"
        for grant in listing.get("grants", ())
    ]
    decided = [f"  {listing_decision(row)}" for row in listing["decisions"]]
    sections = [[f"Needs you · {len(waiting)}", *waiting] if waiting else ["No approvals waiting"]]
    if allowed:
        sections.append(["Allowed without asking", *allowed])
    if decided:
        sections.append(["Decided", *decided])
    return "\n\n".join("\n".join(section) for section in sections)
