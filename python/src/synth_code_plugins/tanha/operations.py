"""Propose, adopt and supersede Tanha entries.

Tanha is the one memory store the agent cannot change on its own. ``propose`` writes
nothing to ``memory/tanha/``: it files a ``memory_adopt`` effect through the daemon approval
path (``propose`` → owner ``approve`` → ``execute``). Delivery of that kind settles in the
journal only (``src/memory_effect.rs``): no file is written to the user's workspace. ``adopt`` and
``supersede`` take that effect id and write only when the effect succeeded and the
approved content is exactly a Tanha intent. Each intent binds its base revision, so two
approvals over the same base cannot both land: the second refuses ``memory_conflict``.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, TypedDict

from synth_code.memory import (
    EntryId,
    ExpectAbsent,
    ExpectCommit,
    MemoryHome,
    MemoryStore,
    Scope,
    WriteReceipt,
    open_store,
)
from synth_code.memory.git_repo import CommitId

from .errors import TanhaRefusal, TanhaRefusalCode, TanhaStage
from .model import STORE, Family, Status, TanhaEntry, decode, encode

__all__ = ["Action", "ApprovalClient", "Draft", "Intent", "Proposal", "adopt", "propose", "supersede"]

EFFECT_PREFIX = "tanha-"
# `files::Action::MemoryAdopt`: approval-gated, delivered in the journal, never to the workspace.
EFFECT_ACTION = "memory_adopt"
_EFFECT = re.compile(r"^tanha-[0-9a-f]{32}$")
_WRITABLE = (Scope.USER, Scope.PROJECT)


class ApprovalClient(Protocol):
    """The daemon client: the ops file edits already use (see docs/engine-v2/APPROVALS.md)."""

    def send(self, op: str, **fields: str) -> dict[str, str]: ...


class Action(StrEnum):
    ADOPT = "adopt"
    SUPERSEDE = "supersede"
    WITHDRAW = "withdraw"


@dataclass(frozen=True, slots=True)
class Draft:
    """What the agent proposes. ``supersedes`` names an adopted entry of the same family."""

    id: EntryId
    family: Family
    title: str
    body: str
    scope: Scope = Scope.USER
    supersedes: EntryId | None = None


class Intent(TypedDict):
    action: str
    family: str
    id: str
    title: str
    body: str
    version: int
    scope: str
    supersedes: str | None
    # The revision the proposal was made against: None = the entry is new in that scope.
    base: str | None
    # For supersede: the superseded entry's revision in the same scope.
    superseded_base: str | None


@dataclass(frozen=True, slots=True)
class Proposal:
    effect: str
    intent: Intent
    receipt: dict[str, str]


def _store(home: MemoryHome, family: Family) -> MemoryStore:
    # The only writer of memory/tanha/: reached solely through an approved effect below.
    return open_store(home, STORE, owner=STORE, folder=family.folder)


def _canonical(intent: Intent) -> str:
    return json.dumps(intent, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _target(intent: Intent) -> str:
    return f"synth-tanha-{intent['family']}-{intent['id']}.json"


def propose(client: ApprovalClient, home: MemoryHome, draft: Draft) -> Proposal:
    """File the adoption (or supersession) as an approval-gated effect. Writes no entry."""
    if draft.scope not in _WRITABLE:
        raise TanhaRefusal(TanhaRefusalCode.ENTRY_INVALID, TanhaStage.PROPOSE,
                           f"scope {draft.scope} is not writable")
    store = _store(home, draft.family)
    current = store.get(draft.id, scope=draft.scope)
    version = 1 if current is None else decode(current).entry.version + 1
    superseded_base = None
    if draft.supersedes is not None:
        old = store.get(draft.supersedes, scope=draft.scope)
        if old is None or decode(old).entry.status is not Status.ADOPTED:
            raise TanhaRefusal(TanhaRefusalCode.NOT_ADOPTED, TanhaStage.PROPOSE,
                               f"{draft.supersedes} is not adopted in scope {draft.scope}")
        superseded_base = None if old.commit is None else str(old.commit)
    intent: Intent = {
        "action": (Action.ADOPT if draft.supersedes is None else Action.SUPERSEDE).value,
        "family": draft.family.value,
        "id": draft.id.value,
        "title": draft.title,
        "body": draft.body,
        "version": version,
        "scope": draft.scope.value,
        "supersedes": None if draft.supersedes is None else draft.supersedes.value,
        "base": None if current is None or current.commit is None else str(current.commit),
        "superseded_base": superseded_base,
    }
    # Validate the entry shape before asking the owner to approve it.
    encode(_entry(intent, Status.ADOPTED))
    return _file(client, intent)


def _file(client: ApprovalClient, intent: Intent) -> Proposal:
    effect = EFFECT_PREFIX + uuid.uuid4().hex
    receipt = client.send("propose", effect=effect, action=EFFECT_ACTION, name=_target(intent),
                          content=_canonical(intent))
    return Proposal(effect, intent, receipt)


def propose_withdrawal(client: ApprovalClient, home: MemoryHome, family: Family,
                       entry_id: EntryId, scope: Scope) -> Proposal:
    if scope not in _WRITABLE:
        raise TanhaRefusal(TanhaRefusalCode.ENTRY_INVALID, TanhaStage.PROPOSE, "read-only scope")
    current = _store(home, family).get(entry_id, scope=scope)
    if current is None or current.commit is None or decode(current).entry.status is not Status.ADOPTED:
        raise TanhaRefusal(TanhaRefusalCode.NOT_ADOPTED, TanhaStage.PROPOSE, str(entry_id))
    prior = decode(current).entry
    intent: Intent = {
        "action": Action.WITHDRAW.value, "family": family.value, "id": entry_id.value,
        "title": prior.title, "body": prior.body, "scope": scope.value, "version": prior.version + 1,
        "base": str(current.commit), "supersedes": None, "superseded_base": None,
    }
    return _file(client, intent)


def withdraw(client: ApprovalClient, home: MemoryHome, effect: str) -> WriteReceipt:
    intent = _approved(client, effect, Action.WITHDRAW)
    store = _store(home, Family(intent["family"]))
    return store.write(encode(_entry(intent, Status.WITHDRAWN)), _expect(intent["base"]),
                       scope=Scope(intent["scope"]))


def _entry(intent: Intent, status: Status) -> TanhaEntry:
    supersedes = intent["supersedes"]
    return TanhaEntry(EntryId(intent["id"]), Family(intent["family"]), intent["title"], intent["body"],
                      intent["version"], status, None if supersedes is None else EntryId(supersedes))


def _approved(client: ApprovalClient, effect: str, action: Action) -> Intent:
    """The owner approved and the daemon delivered exactly this Tanha intent."""
    if not _EFFECT.match(effect):
        raise TanhaRefusal(TanhaRefusalCode.APPROVAL_MISMATCH, TanhaStage.VERIFY, "effect id")
    grant = client.send("preview", effect=effect)
    if grant.get("phase") != "succeeded":
        raise TanhaRefusal(TanhaRefusalCode.APPROVAL_REQUIRED, TanhaStage.VERIFY,
                           f"effect {effect} is {grant.get('phase')!r}, not approved and delivered")
    try:
        intent: Intent = json.loads(grant["content"])
    except (KeyError, json.JSONDecodeError):
        raise TanhaRefusal(TanhaRefusalCode.APPROVAL_MISMATCH, TanhaStage.VERIFY, "content") from None
    if (
        not isinstance(intent, dict)
        or set(intent) != set(Intent.__annotations__)
        or grant["content"] != _canonical(intent)
        or grant.get("name") != _target(intent)
        or grant.get("action") != EFFECT_ACTION
        or intent["action"] != action.value
    ):
        raise TanhaRefusal(TanhaRefusalCode.APPROVAL_MISMATCH, TanhaStage.VERIFY,
                           f"effect {effect} is not an approved Tanha {action.value}")
    return intent


def _expect(base: str | None) -> ExpectAbsent | ExpectCommit:
    return ExpectAbsent() if base is None else ExpectCommit(CommitId(base))


def adopt(client: ApprovalClient, home: MemoryHome, effect: str) -> WriteReceipt:
    """Write an approved adoption. Refuses without approval; conflicts if the base moved."""
    intent = _approved(client, effect, Action.ADOPT)
    store = _store(home, Family(intent["family"]))
    return store.write(encode(_entry(intent, Status.ADOPTED)), _expect(intent["base"]),
                       scope=Scope(intent["scope"]))


def supersede(client: ApprovalClient, home: MemoryHome, effect: str) -> tuple[WriteReceipt, WriteReceipt]:
    """Adopt the successor, then mark the old entry superseded.

    The successor lands first: if marking the old entry fails, retrieval still treats it as
    superseded because an adopted winner names it in ``supersedes``.
    """
    intent = _approved(client, effect, Action.SUPERSEDE)
    old_id = intent["supersedes"]
    if old_id is None:
        raise TanhaRefusal(TanhaRefusalCode.APPROVAL_MISMATCH, TanhaStage.VERIFY, "supersedes missing")
    scope = Scope(intent["scope"])
    store = _store(home, Family(intent["family"]))
    new = store.write(encode(_entry(intent, Status.ADOPTED)), _expect(intent["base"]), scope=scope)
    old = store.get(EntryId(old_id), scope=scope)
    if old is None:
        raise TanhaRefusal(TanhaRefusalCode.NOT_ADOPTED, TanhaStage.APPLY, f"{old_id} vanished")
    prior = decode(old).entry
    retired = TanhaEntry(prior.id, prior.family, prior.title, prior.body, prior.version + 1,
                         Status.SUPERSEDED, prior.supersedes)
    marked = store.write(encode(retired), _expect(intent["superseded_base"]), scope=scope)
    return new, marked
