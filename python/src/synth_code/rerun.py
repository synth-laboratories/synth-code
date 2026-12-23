"""Fill the composer from an earlier request and say what changed since (SUB-250).

Nothing here sends: the request goes out only when the person presses Enter on the filled draft.
The journal keeps no contents of the files a turn read, so a file counts as changed when it was
modified after that turn ended.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from .cells import sanitize_text
from .history import events
from .limits import LIMITS

if TYPE_CHECKING:
    from .client import Client

__all__ = ("Change", "Changed", "Installed", "PastRequest", "Rerun", "changes", "past_request")

_PLUGIN_READ = "plugin_read"


class Change(StrEnum):
    MODEL_GONE = "Model gone"
    MODEL_CHANGED = "Model changed"
    FILE_CHANGED = "File changed"
    FILE_GONE = "File gone"
    FILE_UNCHECKED = "File not checked"
    PLUGIN_GONE = "Plugin removed"
    PLUGIN_OFF = "Plugin off"
    PLUGIN_CHANGED = "Plugin updated"
    PART_LEFT_OUT = "Not included"


@dataclass(frozen=True, slots=True)
class Changed:
    change: Change
    subject: str

    @property
    def label(self) -> str:
        return f"{self.change.value} · {sanitize_text(self.subject)}"


@dataclass(frozen=True, slots=True)
class Installed:
    """A plugin as it stands now."""

    enabled: bool
    revision: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class PastRequest:
    turn: str
    text: str
    model: str
    ended: datetime
    files: tuple[str, ...]
    plugins: tuple[tuple[str, str], ...]
    """Each plugin read by the turn, with the revision that answered."""
    left_out: tuple[str, ...]
    """Kinds of input parts that a text draft cannot carry."""


@dataclass(frozen=True, slots=True)
class Rerun:
    """What the composer gets: the text, one status line, and the list of changes when there are any."""

    text: str
    changed: tuple[Changed, ...]

    @property
    def status(self) -> str:
        return f"Rerun · {len(self.changed)} changed since" if self.changed else "Rerun · no changes found"

    @property
    def overlay(self) -> str:
        return "\n".join(["Changed since", *(f"  {row.label}" for row in self.changed)]) if self.changed else ""


def past_request(client: Client, turn: str | None) -> PastRequest:
    """The owner's last finished request to Core, or the one `turn` names."""
    head = client.send("owner_view")["cursor"]
    inputs: dict[str, Mapping[str, object]] = {}
    models: dict[str, str] = {}
    files: dict[str, dict[str, None]] = {}
    plugins: dict[str, dict[str, str]] = {}
    found: PastRequest | None = None
    for event in events(client, after=max(0, head - LIMITS.rerun_history_events), until=head):
        payload, owner_turn = event["payload"], event["turn"]
        match event["kind"]:
            case "input.received" if payload["from"] == "owner" and payload["target"] == "core":
                inputs[payload["id"]] = payload
            case "input.admitted" if payload["id"] in inputs:
                # After a provider pause the turn that answers has an id of its own.
                inputs[payload["turn"]] = inputs[payload["id"]]
            case "turn.reserved":
                models[payload["id"]] = payload["model"]
            case "tool.finished" if payload["outcome"] == "completed":
                files.setdefault(owner_turn, {}).update(dict.fromkeys(_paths(payload["actions"])))
            case "step.answered":
                plugins.setdefault(owner_turn, {}).update(_plugins(payload["function_calls"]))
            case "turn.finished" if owner_turn in inputs and owner_turn in models and turn in (None, owner_turn):
                parts = inputs[owner_turn]["parts"]
                found = PastRequest(
                    turn=owner_turn,
                    text="\n".join(part["text"] for part in parts if part["type"] == "text"),
                    model=models[owner_turn],
                    ended=datetime.fromisoformat(event["committed_at"]),
                    files=tuple(files.get(owner_turn, ())),
                    plugins=tuple(plugins.get(owner_turn, {}).items()),
                    left_out=tuple(part["type"] for part in parts if part["type"] != "text"),
                )
    if found is None:
        raise ValueError("No earlier request in recent history" if turn is None else f"No finished request {turn} in recent history")
    return found


def changes(
    past: PastRequest,
    *,
    workspace: Path,
    model: str,
    offered: Callable[[str], bool],
    installed: Callable[[str], Installed | None],
) -> tuple[Changed, ...]:
    """What the request met then and would not meet now. `model` is the one that would answer."""
    found: list[Changed] = []
    if not offered(past.model):
        found.append(Changed(Change.MODEL_GONE, past.model))
    elif past.model != model:
        found.append(Changed(Change.MODEL_CHANGED, f"{past.model} → {model}"))
    root = workspace.resolve()
    for name in past.files:
        if (change := _file(root, name, past.ended)) is not None:
            found.append(Changed(change, name))
    for package, revision in past.plugins:
        now = installed(package)
        if now is None:
            found.append(Changed(Change.PLUGIN_GONE, package))
        elif not now.enabled:
            found.append(Changed(Change.PLUGIN_OFF, package))
        elif now.revision != revision:
            found.append(Changed(Change.PLUGIN_CHANGED, package))
    found.extend(Changed(Change.PART_LEFT_OUT, kind) for kind in past.left_out)
    return tuple(found)


def _file(root: Path, name: str, ended: datetime) -> Change | None:
    try:
        path = (root / name).resolve()
        if not path.is_relative_to(root):
            return Change.FILE_UNCHECKED
        modified = path.stat().st_mtime
    except FileNotFoundError:
        return Change.FILE_GONE
    except (OSError, ValueError, RuntimeError):
        return Change.FILE_UNCHECKED
    return Change.FILE_CHANGED if modified > ended.timestamp() else None


def _paths(actions: list[Mapping[str, object]]) -> list[str]:
    return [action["path"] for action in actions if isinstance(action.get("path"), str)]


def _plugins(calls: list[Mapping[str, str]]) -> dict[str, str]:
    """The model wrote these arguments; one that is not a package and its revision was refused then."""
    read: dict[str, str] = {}
    for call in calls:
        if call["name"] != _PLUGIN_READ:
            continue
        try:
            arguments = json.loads(call["arguments"])
        except (ValueError, RecursionError):
            continue
        if isinstance(arguments, dict):
            package, revision = arguments.get("package"), arguments.get("revision")
            if isinstance(package, str) and isinstance(revision, str):
                read[package] = revision
    return read
