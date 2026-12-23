"""Companion RPC for connecting a notebook to the attached coding run (SUB-1144).

The app says which notebook and what to share. The run and its workspace come from the attached
session, so the app cannot name another run's.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

from .. import notebook_connection as connections
from ..mcp_host.refusal import McpRefusal
from ..mcp_host.registry import Home
from ..notebook_access import AccessError
from ..notebook_agent_names import name_run
from ..notebook_connection import ConnectionRefused, Project, RunAccess, RunIdentity, Share
from ..notebook_project import ProjectError
from ..notebook_threads import ThreadError
from ..notebook_views_schema import ViewError
from ..notebook_writeup import review_request
from ..notebook_writeup_record import WriteupError
from ..notebook_writeup_review import WriteupReviewError
from ..side_panel import ADVISOR_AGENT, profile_side_agents
from ..terminal_mcp import McpRefused
from ..writeup_advisor import advisor_reviewer
from .bridge_stream import BridgeProtocolError
from .notebook_connect import ConnectError, Setup, Workspace, open_project

__all__ = ("NOTEBOOK_RPC_ACTIONS", "NotebookBridgeError", "dispatch_notebook_rpc")

NOTEBOOK_RPC_ACTIONS: Final[frozenset[str]] = frozenset({
    "notebook-connection", "notebook-connect", "notebook-disconnect", "notebook-writeup-review",
})
# Stands for a connection whose record cannot be read. The owner can still end it.
_UNREAD: Final = "unread"
_PLACE: Final = frozenset({"owner", "notes_root"})
_CONNECT: Final = _PLACE | {"share", "files", "access", "revision", "duration_seconds", "setup"}
_REVIEW: Final = _PLACE | {"question_id"}
_ARGUMENTS: Final[Mapping[str, frozenset[str]]] = {"notebook-connect": _CONNECT, "notebook-writeup-review": _REVIEW}
_REFUSALS: Final = (
    ConnectError, ConnectionRefused, AccessError, ProjectError, ThreadError, ViewError, McpRefused, McpRefusal,
    WriteupError, WriteupReviewError,
)


class NotebookBridgeError(BridgeProtocolError):
    """Typed refusal for the notebook connection RPCs."""


class Availability(StrEnum):
    """When the run can use what it was given. Core lists a turn's servers once, as the turn starts."""

    NOW = "now"
    NEXT_TURN = "next_turn"


def _arguments(arguments: Mapping[str, Any], expected: frozenset[str]) -> None:
    if set(arguments) != expected:
        raise NotebookBridgeError("invalid_notebook_arguments", "Unexpected or missing arguments.")


def _folder(value: object, name: str) -> Path:
    if not isinstance(value, str) or not value.startswith("/") or "\0" in value or len(value) > 4096:
        raise NotebookBridgeError("invalid_notebook_arguments", f"{name} must be an absolute path.")
    return Path(value)


def _setup(value: object) -> Setup:
    fields = {"file": str, "adds": str, "creates_file": bool, "trusts": bool}
    if not isinstance(value, Mapping) or {key: type(item) for key, item in value.items()} != fields:
        raise NotebookBridgeError("invalid_notebook_arguments", "setup must be the setup that was shown.")
    return Setup(**value)


def _files(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > connections.TARGETS_MAX or not all(isinstance(name, str) for name in value):
        raise NotebookBridgeError("invalid_notebook_arguments", "files must be the names that were shown.")
    return tuple(value)


def _owner_run(local: Any) -> str:
    client = local.client
    if client is None or not isinstance(client.run, str) or not client.run:
        raise NotebookBridgeError("notebook_run_unattached", "No coding run is attached.")
    if client.viewer is not None:
        raise NotebookBridgeError("desktop_owner_required", "Notebook access is the owner's to give.")
    return client.run


def _availability(local: Any, workspace: Workspace) -> Availability:
    offered = workspace.offered_since()
    if offered is None:
        return Availability.NOW
    began = [
        datetime.fromisoformat(event["at"]).timestamp()
        for event in local.client.snapshot()["active_turns"] if event["payload"].get("role") == "core"
    ]
    return Availability.NEXT_TURN if any(at < offered for at in began) else Availability.NOW


def _title(local: Any, run: str) -> str:
    """The first words of the attached session, which the app shows as its title."""
    known = getattr(local, "desktop_opening", None)
    return known[1]["text"] if known and known[0][0] == run else ""


def _held(workspace: Workspace, project: Project, owner: Path, identity: RunIdentity) -> str | None:
    """The connection the run has. When its record is damaged, what this notebook has open for it, so it can be ended."""
    try:
        return workspace.held(identity.run)
    except ConnectionRefused:
        return connections.open_id(project, owner, identity) or _UNREAD


def _status(local: Any, workspace: Workspace, run: str, owner: Path, notes_root: Path) -> dict[str, Any]:
    project = open_project(owner, notes_root)
    identity = RunIdentity(str(workspace.directory), run)
    held = _held(workspace, project, owner, identity)
    if (title := _title(local, run)) and held is not None:
        name_run(project, owner, identity.workspace, run, title)
    shown = [
        row for row in connections.listing(project, owner)
        if row["workspace"] == identity.workspace and row["run"] == identity.run
    ]
    active = shown[0] if shown and shown[0]["state"] == connections.ConnectionState.ACTIVE else None
    return {
        "run": run,
        "workspace": identity.workspace,
        "revision": project.read().revision,
        "setup": asdict(workspace.setup()),
        "connection": shown[0] if shown else None,
        "held": held,
        "available": None if active is None else str(_availability(local, workspace)),
    }


def _review(local: Any, owner: Path, notes_root: Path, question_id: object) -> dict[str, Any]:
    """Ask the attached run's Advisor about the draft of the folder that run works in.

    It never waits here: the first call queues the review and later ones read it, so the app decides
    how long it holds the draft back.
    """
    if question_id is not None and (not isinstance(question_id, str) or not 0 < len(question_id) <= 128):
        raise NotebookBridgeError("invalid_notebook_arguments", "question_id must be an entry or null.")
    project = open_project(owner, notes_root)
    if project.root.resolve() != Path(local.workspace).resolve():
        raise NotebookBridgeError("notebook_other_workspace", "The attached run works in another folder.")
    profile = local.client.send("owner_view")["profile"]
    on = ADVISOR_AGENT in profile_side_agents(profile) or profile.get("advisor") is True
    reviewer = advisor_reviewer(local.client, enabled=on, wait_seconds=0)
    return reviewer(review_request(project, owner, question_id), owner).wire()


def dispatch_notebook_rpc(local: Any, action: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    run = _owner_run(local)
    _arguments(arguments, _ARGUMENTS.get(action, _PLACE))
    owner, notes_root = _folder(arguments["owner"], "owner"), _folder(arguments["notes_root"], "notes_root")
    workspace = Workspace(Home(), local.workspace)
    try:
        match action:
            case "notebook-connection":
                pass
            case "notebook-connect":
                access = arguments["access"]
                if access not in tuple(RunAccess):
                    raise NotebookBridgeError("invalid_notebook_arguments", "Unknown access.")
                workspace.connect(
                    owner, notes_root, run, Share.from_wire(arguments["share"]), RunAccess(access),
                    files=_files(arguments["files"]), revision=arguments["revision"], duration_seconds=arguments["duration_seconds"],
                    shown=_setup(arguments["setup"]),
                )
            case "notebook-writeup-review":
                return _review(local, owner, notes_root, arguments["question_id"])
            case "notebook-disconnect":
                workspace.disconnect(run, owner, notes_root)
            case _:
                raise NotebookBridgeError("unknown_notebook_action", f"Unknown RPC {action!r}.")
        return _status(local, workspace, run, owner, notes_root)
    except _REFUSALS as error:
        raise NotebookBridgeError(str(error.code), str(error)) from error
