"""`/memory`: show and change this project's saved preference and recall, journaled per change.

Every change writes the local store first, then sends ONE `memory.record` owner command so the
run's journal holds the fact. A send that fails leaves the change saved and says so on the row
(`Saved · not journaled`); nothing is rolled back silently.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, assert_never
from uuid import uuid4

from .budgeted_recall import (
    BudgetedRecallStore,
    RecallError,
    RecallKind,
    create_recall_entry,
)
from .interaction_preferences import (
    ALLOWED_PREFERENCE_DOMAINS,
    DefaultScope,
    InteractionId,
    InteractionScope,
    PreferenceError,
    PreferenceKey,
    PreferenceLayer,
    PreferenceScope,
    PreferenceStore,
    ProjectScope,
    ScopeRef,
    preferences_path,
    validate_preference_key_value,
)
from .limits import LIMITS
from .memory_labels import (
    disagreement_row,
    memory_change_text,
    memory_key_word,
    preference_label,
    source_label,
    value_label,
)
from .preference_migration import open_preferences, open_store, standing_disagreements

if TYPE_CHECKING:
    from .client import Client
    from .commands import Command, Dock, StatusRow

__all__ = [
    "MEMORY_RECORD_COMMAND",
    "InteractionSettings",
    "MemoryCommandError",
    "MemoryFactKind",
    "MemoryOutcome",
    "MemoryStores",
    "interaction_settings",
    "memory_handler",
    "preference_row",
    "recall_row",
    "run_memory_command",
]

MEMORY_RECORD_COMMAND = "memory.record"
UNITS_KEY = "reporting_units"
RECALL_SOURCE = "owner"
USAGE = "/memory [KEY VALUE [SCOPE]|undo [SCOPE]|reset|recall on|recall off [--forget]|remember TEXT]"
_BUILT_IN = frozenset({PreferenceLayer.SYSTEM_DEFAULT, PreferenceLayer.UNDO, PreferenceLayer.RESET})


class MemoryFactKind(StrEnum):
    PREFERENCE_REVISED = "preference_revised"
    PREFERENCE_UNDONE = "preference_undone"
    RECALL_CHANGED = "recall_changed"
    RECALL_ENTRY_ADDED = "recall_entry_added"


class MemoryCommandError(ValueError):
    """A typed `/memory` failure: which stage failed and why, shown as one row."""

    def __init__(self, stage: str, detail: str) -> None:
        super().__init__(f"Memory {stage} failed · {detail}")
        self.stage = stage
        self.detail = detail


class OwnerSender(Protocol):
    def send(self, op: str, **fields: Any) -> object: ...


@dataclass(frozen=True, slots=True)
class MemoryStores:
    preferences: Path
    recall: Path
    # The bound project and run state whose 0.0.6 side-angel files still have to move.
    workspace: Path | None = None
    state: Path | None = None
    interaction: InteractionId | None = None

    @classmethod
    def from_home(cls, home: Path | None = None) -> MemoryStores:
        if home is None:
            explicit = os.environ.get("SYNTH_CODE_HOME")
            home = Path(explicit).expanduser() if explicit and explicit.strip() else Path.home() / ".synth-code"
        return cls(home / "interaction-preferences.json", home / "budgeted-recall.json")

    @classmethod
    def for_client(cls, client: Client, workspace: Path | None, *, state: Path | None = None) -> MemoryStores:
        """The login's stores as this attached client sees them, its side-angel interaction included."""
        stores = replace(cls.from_home(), workspace=workspace, state=state)
        if workspace is None:
            return stores
        from .session import project_id_for

        document = _open_preferences(stores).document
        project_id = project_id_for(workspace)
        if project_id not in document.interactions:
            return stores
        return replace(stores, interaction=_attached_interaction(client, workspace))


def _attached_interaction(client: Client, workspace: Path) -> InteractionId | None:
    """This run's side-angel interaction; None when the runtime reports that none is attached."""
    from .client import Rejected
    from .companion.state import Session
    from .companion.storage import Local

    try:
        head, _ = Session(Local(client, workspace)).snapshot()
    except Rejected:
        return None
    return InteractionId(head.scope, head.epoch)


@dataclass(frozen=True, slots=True)
class MemoryOutcome:
    """Rows for the screen; `journaled` False means a saved change has no journal fact."""

    rows: tuple[str, ...]
    journaled: bool = True
    facts: tuple[dict[str, Any], ...] = field(default=())

    @property
    def exit_code(self) -> int:
        return 0 if self.journaled else 1


def _entries_label(count: int) -> str:
    return f"{count} entry" if count == 1 else f"{count} entries"


def preference_row(store: PreferenceStore, project_id: str, interaction: InteractionId | None = None) -> str:
    eff = store.resolve(project_id, UNITS_KEY, interaction=interaction)
    # The revision stays in the journal fact; `rev 2` meant nothing on screen (qhd51).
    return f"Units · {value_label(eff.value)} · {source_label(eff)}"


def _chosen_rows(store: PreferenceStore, project_id: str, interaction: InteractionId | None) -> tuple[str, ...]:
    """One row for each other key the owner has set."""
    resolved = store.resolve_all(project_id, interaction=interaction)
    return tuple(
        f"{preference_label(key)} · {value_label(eff.value)} · {source_label(eff)}"
        for key, eff in resolved.items() if key != UNITS_KEY and eff.source_layer not in _BUILT_IN
    )


@dataclass(frozen=True, slots=True)
class InteractionSettings:
    """What one side-angel session set for itself, as last recorded."""

    session: str
    epoch: str
    settings: dict[str, str]

    def to_dict(self) -> dict[str, object]:
        return {"session": self.session, "epoch": self.epoch, "settings": self.settings}


def interaction_settings(store: PreferenceStore, project_id: str) -> tuple[InteractionSettings, ...]:
    interactions = store.document.interactions
    sessions = interactions.get(project_id, {})
    return tuple(
        InteractionSettings(session, record.epoch, {key.value: row.value.value for key, row in rows.items()})
        for session, record in sessions.items()
        if (rows := record.history.current.layer(PreferenceLayer.INTERACTION))
    )


def recall_row(recall: BudgetedRecallStore, project_id: str) -> str:
    if not recall.is_workspace_opted_in(project_id):
        return "Recall · off"
    return f"Recall · on · {_entries_label(len(recall.active_entries(project_id)))}"


def _record(client: OwnerSender | None, kind: MemoryFactKind, project_id: str, body: dict[str, Any]) -> dict[str, Any] | None:
    """Send one `memory.record`; the fact on success, None when the runtime did not take it."""
    fact = {"request_id": str(uuid4()), "kind": kind.value, "project_id": project_id, "body": body}
    if client is None:
        return None
    try:
        reply = client.send(MEMORY_RECORD_COMMAND, **fact)
    except Exception:  # noqa: BLE001 - the change is saved; the row reports it was not journaled
        return None
    if (
        not isinstance(reply, dict)
        or type(reply.get("seq")) is not int
        or reply["seq"] <= 0
        or type(reply.get("replayed")) is not bool
    ):
        return None
    return fact


def _changed(client: OwnerSender | None, kind: MemoryFactKind, project_id: str, body: dict[str, Any]) -> MemoryOutcome:
    """One change: its row reads as the journal fact's lasting `Memory · …` row does."""
    row = f"Memory · {memory_change_text(kind.value, body)}"
    fact = _record(client, kind, project_id, body)
    if fact is None:
        return MemoryOutcome((row, "Saved · not journaled"), journaled=False)
    return MemoryOutcome((row,), facts=(fact,))


def _open_preferences(stores: MemoryStores) -> PreferenceStore:
    try:
        if stores.workspace is not None and stores.preferences == preferences_path():
            return open_preferences(stores.workspace, state=stores.state)
        return open_store(stores.preferences)
    except PreferenceError as error:
        raise MemoryCommandError("read", f"preferences unreadable ({error})") from error


def _open_recall(stores: MemoryStores) -> BudgetedRecallStore:
    try:
        return BudgetedRecallStore(stores.recall)
    except RecallError as error:
        raise MemoryCommandError("read", f"recall unreadable ({error})") from error


def _show(stores: MemoryStores, project_id: str, _client: OwnerSender | None, _args: list[str]) -> MemoryOutcome:
    store = _open_preferences(stores)
    return MemoryOutcome((
        preference_row(store, project_id, stores.interaction),
        *_chosen_rows(store, project_id, stores.interaction),
        *(disagreement_row(item) for item in standing_disagreements(store, project_id)),
        recall_row(_open_recall(stores), project_id),
    ))


def _scope(stores: MemoryStores, project_id: str, args: list[str]) -> tuple[ScopeRef, PreferenceLayer]:
    """Where a change goes: this project unless the last word names another scope."""
    try:
        scope = PreferenceScope(args[0]) if args else PreferenceScope.PROJECT
    except ValueError as error:
        raise MemoryCommandError("scope", f"choose {' | '.join(PreferenceScope)}") from error
    match scope:
        case PreferenceScope.PROJECT:
            return ProjectScope(project_id), PreferenceLayer.EXPLICIT_CORRECTION
        case PreferenceScope.DEFAULT:
            return DefaultScope(), PreferenceLayer.USER_DEFAULT
        case PreferenceScope.INTERACTION:
            if stores.interaction is None:
                raise MemoryCommandError("scope", "no interaction is open")
            return InteractionScope(project_id, stores.interaction), PreferenceLayer.INTERACTION
        case _:
            assert_never(scope)


def _set(key: PreferenceKey) -> Callable[[MemoryStores, str, OwnerSender | None, list[str]], MemoryOutcome]:
    word, allowed = memory_key_word(key), ALLOWED_PREFERENCE_DOMAINS[key]

    def run(stores: MemoryStores, project_id: str, client: OwnerSender | None, args: list[str]) -> MemoryOutcome:
        if len(args) not in (1, 2) or args[0] not in allowed:
            raise MemoryCommandError(word, f"choose {' | '.join(allowed)}")
        ref, layer = _scope(stores, project_id, args[1:])
        store = _open_preferences(stores)
        _, value = validate_preference_key_value(key, args[0])
        try:
            change = store.set_settings(ref, {key: value}, layer=layer, reason=f"/memory {word}")[0]
        except PreferenceError as error:
            raise MemoryCommandError("save", str(error)) from error
        body = {"key": key.value, "value": args[0], "layer": layer.value, "revision": change.revision}
        return _changed(client, MemoryFactKind.PREFERENCE_REVISED, project_id, body)

    return run


def _undo(stores: MemoryStores, project_id: str, client: OwnerSender | None, args: list[str]) -> MemoryOutcome:
    if len(args) > 1:
        raise MemoryCommandError("undo", "takes one scope")
    ref, _ = _scope(stores, project_id, args)
    store = _open_preferences(stores)
    before = {key: row.value for key, row in store.resolve_all(project_id, interaction=stores.interaction).items()}
    try:
        change = store.undo_scope(ref, reason="/memory undo")
    except PreferenceError as error:
        raise MemoryCommandError("undo", str(error)) from error
    if change is None:
        return MemoryOutcome(("Nothing to undo",))
    after = store.resolve_all(project_id, interaction=stores.interaction)
    # The fact names one key: the one this undo changed, else Units as before.
    key = next((name for name, row in after.items() if row.value != before[name]), UNITS_KEY)
    body = {"key": key, "value": after[key].value, "revision": change.revision, "action": "undo"}
    return _changed(client, MemoryFactKind.PREFERENCE_UNDONE, project_id, body)


def _reset(stores: MemoryStores, project_id: str, client: OwnerSender | None, args: list[str]) -> MemoryOutcome:
    if args:
        raise MemoryCommandError("reset", "takes no arguments")
    store = _open_preferences(stores)
    try:
        change = store.reset_project(project_id, reason="/memory reset")
    except PreferenceError as error:
        raise MemoryCommandError("reset", str(error)) from error
    value = store.resolve(project_id, UNITS_KEY, interaction=stores.interaction).value
    body = {"key": UNITS_KEY, "value": value, "revision": change.revision, "action": "reset"}
    return _changed(client, MemoryFactKind.PREFERENCE_UNDONE, project_id, body)


def _recall(stores: MemoryStores, project_id: str, client: OwnerSender | None, args: list[str]) -> MemoryOutcome:
    if args == ["on"]:
        recall = _open_recall(stores)
        try:
            recall.set_workspace_opt_in(project_id, True)
        except RecallError as error:
            raise MemoryCommandError("recall", str(error)) from error
        body = {
            "enabled": True,
            "generation": recall.grant_generation(project_id),
            "revoked_entries": [],
            "forgotten_optional": False,
        }
        return _changed(client, MemoryFactKind.RECALL_CHANGED, project_id, body)
    if args in (["off"], ["off", "--forget"]):
        from .session import revoke_project_recall

        forget = args == ["off", "--forget"]
        entries = tuple(entry.entry_id for entry in _open_recall(stores).active_entries(project_id))
        try:
            receipt = revoke_project_recall(
                project_id=project_id, recall_store_path=stores.recall, entry_ids=entries, forget_optional=forget
            )
        except (RecallError, ValueError) as error:
            raise MemoryCommandError("recall", str(error)) from error
        revoked = list(receipt["revoked_entries"])  # type: ignore[call-overload]
        body = {
            "enabled": False,
            "generation": receipt["grant_generation"],
            "revoked_entries": revoked,
            "forgotten_optional": forget,
        }
        return _changed(client, MemoryFactKind.RECALL_CHANGED, project_id, body)
    raise MemoryCommandError("recall", "choose on | off | off --forget")


def _remember(stores: MemoryStores, project_id: str, client: OwnerSender | None, args: list[str]) -> MemoryOutcome:
    text = " ".join(args).strip()
    if not text:
        raise MemoryCommandError("remember", "nothing to remember")
    if len(text) > LIMITS.memory_remember_chars:
        raise MemoryCommandError("remember", f"longer than {LIMITS.memory_remember_chars} characters")
    recall = _open_recall(stores)
    if not recall.is_workspace_opted_in(project_id):
        return MemoryOutcome(("Recall is off",), journaled=True)
    revision = recall.mutation_seq + 1
    try:
        entry = create_recall_entry(
            entry_id=f"mem-{uuid4().hex}",
            workspace_id=project_id,
            source_id=RECALL_SOURCE,
            kind=RecallKind.DECISION,
            task_tags=(),
            version_tag=str(revision),
            summary=text,
            evidence_ref="memory-command",
            created_ts=time.time(),
        )
        recall.add_entry(entry)
    except RecallError as error:
        raise MemoryCommandError("remember", str(error)) from error
    # The fact carries the entry's id and revision only; its text stays in the memory store.
    body = {"entry_id": entry.entry_id, "revision": recall.mutation_seq}
    return _changed(client, MemoryFactKind.RECALL_ENTRY_ADDED, project_id, body)


_ACTIONS: dict[str, Callable[[MemoryStores, str, OwnerSender | None, list[str]], MemoryOutcome]] = {
    "": _show,
    **{memory_key_word(key): _set(key) for key in PreferenceKey},
    "undo": _undo,
    "reset": _reset,
    "recall": _recall,
    "remember": _remember,
}


def run_memory_command(
    rest: str, *, project_id: str, client: OwnerSender | None, stores: MemoryStores | None = None
) -> MemoryOutcome:
    """Run `/memory REST` for ``project_id``; raises `MemoryCommandError` for typed refusals."""
    words = rest.split()
    action = words[0] if words else ""
    handler = _ACTIONS.get(action)
    if handler is None:
        raise MemoryCommandError("command", f"usage {USAGE}")
    if not project_id:
        raise MemoryCommandError("project", "no workspace is bound to this run")
    return handler(stores or MemoryStores.from_home(), project_id, client, words[1:])


def memory_handler(command: Command, client: Client) -> Dock | StatusRow:
    """Slash-registry entry: `/memory` rows for the workspace bound to the attached run.

    A journaled change answers in the transcript itself: the lasting `You › /memory …` echo and
    the `Memory · …` row painted from its journal fact, in every attached client. An overlay over
    the transcript hid the earlier rows for a second after each change (qjf51), so only the
    listing (`/memory`, no change) answers in an overlay.
    """
    from .client import bound_workspace
    from .commands import Dock, StatusRow
    from .session import project_id_for

    workspace = bound_workspace(client)
    project_id = "" if workspace is None else project_id_for(workspace)
    stores = MemoryStores.for_client(client, workspace, state=client.state)
    outcome = run_memory_command(command.rest, project_id=project_id, client=client, stores=stores)
    if not outcome.journaled:
        # Saved but not journaled: the caller sees a failure, and the row still says it was saved.
        raise MemoryCommandError("journal", f"{outcome.rows[0]} · not journaled")
    if outcome.facts:
        return StatusRow("")
    # qra51: the status answer docks above the composer with the transcript in view, and stays
    # until Esc or the next input; its `You › /memory` echo stays in the transcript.
    from functools import partial

    return Dock(partial(_status_lines, outcome.rows))


def _status_lines(rows: tuple[str, ...], _width: int) -> list[tuple[object, ...]]:
    from .context_panel import Segment

    return [(Segment(row),) for row in rows]
