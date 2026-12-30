"""Owner-initiated branches of a project thread and the transcript they inherit."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .. import run_reach
from ..agent_progress import without_handoff_markers
from ..carried_history import carried_row, forked_words
from ..client import Rejected, bound_workspace
from ..history_wire import message_text
from ..limits import LIMITS
from .recorded_threads import CONVERSATION_RUN, conversations_root

KINDS = ("history.carried", "run.forked")


def fork(local: Any, args: Mapping[str, object]) -> dict[str, object]:
    """The owner pipe has checked the source and epoch. Only the new id crosses from the app."""
    into = args.get("into")
    if set(args) != {"epoch", "into"} or not isinstance(into, str) or not CONVERSATION_RUN.fullmatch(into):
        raise ValueError("invalid_arguments")
    client = local.client
    workspace = bound_workspace(client)
    if workspace != local.workspace or workspace.resolve().is_relative_to(conversations_root().resolve()):
        # A loose conversation has a private, single-run directory. Never append another run there.
        raise ValueError("fork_project_required")
    if into == client.run:
        raise ValueError("invalid_arguments")
    # Mirror the terminal. Inherit privacy restrictions before a client could use the branch.
    run_reach.inherit(run_reach.state_folder(), workspace, client.run, into)
    try:
        receipt = client.send("fork", into=into)
    except Rejected as error:
        if (error.refusal or {}).get("code") == "fork_history_empty":
            raise ValueError("fork_history_empty") from error
        raise
    if receipt.get("run") != into or receipt.get("source") != client.run:
        raise ValueError("fork_identity_changed")
    return receipt


def opening(kind: str, payload: Mapping[str, Any]) -> str | None:
    """A branch is findable before it has a message of its own, even if the original is archived."""
    if kind == "history.carried" and payload.get("speaker") == "owner" and isinstance(payload.get("text"), str):
        prefix = "" if payload.get("moved") else "Branch · "
        return (prefix + payload["text"])[:LIMITS.thread_opening_chars_max]
    if kind == "run.forked":
        if payload.get("transfer"):
            return forked_words(payload)[:LIMITS.thread_opening_chars_max]
        return ("Branch · " + payload["source"])[:LIMITS.thread_opening_chars_max]
    return None


def message(client: Any, event: Mapping[str, Any]) -> dict[str, Any] | None:
    """The same owner, assistant and stopped-turn rows as the terminal, with no runnable input ids."""
    payload = event["payload"]
    if event["kind"] == "run.forked":
        role, text = "activity", forked_words(payload)
    else:
        if payload.get("text_ref") is not None and "text" not in payload:
            payload = {**payload, "text": message_text(client, payload)}
        row = carried_row(payload)
        if row is None:
            return None
        role = {"core": "agent", "user": "user", "status": "activity"}[row.style]
        text = without_handoff_markers(row.text) if role == "agent" else row.text
        if row.speaker == "Wake":
            text = "Wake · " + text
    return {"seq": event["seq"], "turn": None, "recipient": "core", "role": role, "text": text}
