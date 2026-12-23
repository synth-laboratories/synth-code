"""The Mac app's memory rows: the same `/memory` code path, so journal facts are identical.

`desktop-memory` takes one of a fixed set of `/memory` commands and answers with the rows the
command printed plus the current Units and Recall rows, so the app can update them in place.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..interaction_preferences import ALLOWED_PREFERENCE_DOMAINS
from ..limits import LIMITS
from ..memory_command import (
    UNITS_KEY,
    MemoryCommandError,
    MemoryStores,
    _open_preferences,
    _open_recall,
    preference_row,
    recall_row,
    run_memory_command,
)
from ..memory_labels import value_label

UNITS_VALUES: tuple[str, ...] = ALLOWED_PREFERENCE_DOMAINS[UNITS_KEY]
DESKTOP_MEMORY_COMMANDS: frozenset[str] = frozenset(
    {"", "undo", "recall on", "recall off", *(f"units {value}" for value in UNITS_VALUES)}
)


def _project_id(client: Any) -> str:
    from ..client import bound_workspace
    from ..session import project_id_for

    workspace = bound_workspace(client)
    return "" if workspace is None else project_id_for(workspace)


def memory_state(project_id: str, stores: MemoryStores) -> dict[str, Any]:
    """The Units and Recall rows and what their controls offer."""
    preferences = _open_preferences(stores)
    recall = _open_recall(stores)
    return {
        "units": preference_row(preferences, project_id, stores.interaction),
        "units_value": preferences.resolve(project_id, UNITS_KEY, interaction=stores.interaction).value,
        "units_choices": [[value, value_label(value)] for value in UNITS_VALUES],
        "can_undo": preferences.can_undo(project_id),
        "recall": recall_row(recall, project_id),
        "recall_on": recall.is_workspace_opted_in(project_id),
    }


def desktop_memory(client: Any, args: Mapping[str, Any], *, stores: MemoryStores | None = None,
                   project_id: str | None = None) -> dict[str, Any]:
    """Run one `/memory` command for the bound project; a failed journal send says `Saved · not journaled`."""
    from .. import edition

    if not edition.feature_available(edition.Feature.MEMORY):
        # The same gate `/memory` has in the slash registry.
        raise ValueError("memory_unavailable")
    command = args.get("command")
    if command == "remember":
        # Keep the operation fixed. A note is data, never a slash command.
        note = args.get("note")
        if (set(args) != {"epoch", "command", "note"} or not isinstance(note, str)
                or not note.strip() or len(note) > LIMITS.memory_remember_chars
                or not note.isprintable()):
            raise ValueError("invalid_memory_note")
        command = f"remember {note}"
    elif set(args) != {"epoch", "command"} or not isinstance(command, str) or command not in DESKTOP_MEMORY_COMMANDS:
        raise ValueError("invalid_memory_command")
    from ..client import bound_workspace

    stores = stores or MemoryStores.for_client(client, bound_workspace(client), state=client.state)
    project = _project_id(client) if project_id is None else project_id
    try:
        outcome = run_memory_command(command, project_id=project, client=client, stores=stores)
    except MemoryCommandError as error:
        message = "Memory unavailable" if "note" in args else str(error)
        return {"rows": [message], "journaled": True, "refused": True, **memory_state(project, stores)}
    rows = [] if command == "" else list(outcome.rows)
    return {"rows": rows, "journaled": outcome.journaled, "refused": False, **memory_state(project, stores)}
