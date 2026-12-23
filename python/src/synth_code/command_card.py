"""What the owner reads on a command card. Two different commands never show the same text."""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Sequence
from hashlib import sha256
from typing import Final

from .approval_marks import visible
from .automation_times import span_text
from .limits import LIMITS
from .panel_card import PanelCard, PanelCardRefused, is_panel_card, panel_card
from .redact import redact

__all__ = (
    "COMMAND_RUN",
    "command_card",
    "command_run_listing",
    "command_run_preview",
    "command_run_summary",
    "command_words",
    "exact",
    "limit_words",
    "network_words",
    "read_only_command",
    "shown_command",
    "write_words",
)

COMMAND_RUN: Final = "command_run"  # SYN-6712: a flat card (src/command_run.rs CommandCard), not research arguments
# Text that already looks like one of `visible`'s marks.
_MARK_LIKE: Final = re.compile("[\u2400-\u2421]|⟨(?=U\\+)")


def exact(text: str) -> str:
    """TEXT with hidden characters marked, and any character that imitates a mark named by code point."""
    return visible(_MARK_LIKE.sub(lambda match: f"⟨U+{ord(match[0]):04X}⟩", text))


def _body(content: str) -> dict | None:
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def command_card(content: str) -> dict | None:
    """A `command_run` card's fields (command, cwd, timeout_seconds, writes, network), or None.

    The card body is the digest-bound effect content (src/command_run.rs `CommandCard`). An argument
    list is quoted as a shell would need it, so its boundaries show. A card without one of its limits is None and
    shows as its raw content: a limit nobody wrote is never drawn as the narrow one."""
    body = _body(content)
    if body is None or body.get("tool") != COMMAND_RUN:
        return None
    command, cwd, seconds, writes, network = (
        body.get(name) for name in ("command", "cwd", "timeout_seconds", "writes", "network"))
    if (
        not isinstance(command, dict) or not isinstance(cwd, str) or type(seconds) is not int
        or not isinstance(writes, list) or not all(isinstance(path, str) for path in writes)
        or network not in ("on", "off")
    ):
        return None
    if command.get("kind") == "argv" and isinstance(command.get("argv"), list):
        text = shlex.join(map(str, command["argv"]))
    elif command.get("kind") == "shell" and isinstance(command.get("command"), str):
        text = command["command"]
    else:
        return None
    return {"command": text, "shell": command.get("kind") == "shell", "cwd": cwd, "timeout_seconds": seconds,
            "writes": writes, "network": network == "on"}


def read_only_command(content: str) -> bool:
    """Mirror command_run::is_read_only. Either missing permission keeps the card."""
    body = _body(content)
    return (
        body is not None and body.get("tool") == COMMAND_RUN
        and body.get("writes") == [] and body.get("network") == "off"
    )


def command_words(command: str, *, shell: bool) -> str:
    """`$ make lint` for shell text; the words of a program that no shell reads have no `$`."""
    return f"$ {exact(command)}" if shell else exact(command)


def write_words(writes: Sequence[str]) -> str:
    """`Writes out, 'my logs'`: each path quoted where a separator or a space would blur it."""
    return "Writes " + (
        ", ".join("'nothing'" if path == "nothing" else exact(shlex.quote(path)) for path in writes) or "nothing")


def network_words(network: bool) -> str:
    return "Network on" if network else "Network off"


def limit_words(cwd: str, timeout_seconds: int, writes: Sequence[str], *, network: bool) -> str:
    """`In this folder · Up to 30 s · Writes out · Network off`: everything a command may touch, on every card."""
    where = "this folder" if cwd == "." else exact(shlex.quote(cwd))
    return " · ".join((
        f"In {where}", f"Up to {span_text(timeout_seconds * 1000)}", write_words(writes), network_words(network)))


def _limits(card: dict) -> str:
    return limit_words(card["cwd"], card["timeout_seconds"], card["writes"], network=card["network"])


def _panel(content: str) -> PanelCard | None:
    """A panel program's card. A broken one is None and shows as its raw content; it never starts."""
    if not is_panel_card(content):
        return None
    try:
        return panel_card(content)
    except PanelCardRefused:
        return None


def command_run_summary(content: str) -> str:
    """A `command_run` card's first line: the command and what it may touch."""
    if (panel := _panel(content)) is not None:
        return panel.summary()
    card = command_card(content)
    if card is None:
        return "Command run"
    return f"Run {command_words(card['command'], shell=card['shell'])} · {_limits(card)}"


def command_run_preview(content: str) -> list[str] | None:
    """Every field the owner approves: the command, then on a row of its own what it may touch."""
    if (panel := _panel(content)) is not None:
        return panel.rows()
    card = command_card(content)
    if card is None:
        return None
    return [command_words(card["command"], shell=card["shell"]), _limits(card)]


def command_run_listing(card: dict) -> str:
    """One row of `approvals`: the same fields as the card."""
    return f"{command_words(card['command'], shell=card['shell'])} · {_limits(card)}"


def shown_command(command: str) -> str:
    """COMMAND as a card shows it: secrets redacted, whitespace runs joined into one space and
    non-printables marked. A command that is not shown whole carries its digest."""
    redacted, _ = redact(command)
    shown = " ".join(redacted.split())
    limit = LIMITS.approval_probe_command_chars_max
    if shown == command and len(shown) <= limit:
        return exact(shown)
    digest = f" · sha256 {sha256(command.encode()).hexdigest()[: LIMITS.approval_hash_chars_shown]}…"
    if len(shown) > limit - len(digest):
        shown = shown[: limit - len(digest) - 1] + "…"
    return exact(shown) + digest
