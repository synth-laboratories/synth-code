"""Agent tools: retrieve applicable entries, propose new ones, apply approved effects.

``tanha_retrieve`` reads through the journaled path. ``tanha_propose`` files an approval
card and writes nothing. ``tanha_adopt`` / ``tanha_supersede`` only apply an effect the
owner approved and the daemon delivered; without one they refuse ``tanha_approval_required``.
"""

from __future__ import annotations

from typing import TypedDict

from synth_code.memory import EntryId, MemoryEntryInvalid, MemoryHome, Scope, WriteReceipt
from synth_code.memory.journal import ReadSink

from .errors import TanhaRefusal, TanhaRefusalCode, TanhaStage
from .model import CheckedIn, Family, Resolved
from .operations import ApprovalClient, Draft, adopt, propose, propose_withdrawal, supersede, withdraw
from .retrieve import SESSION_FAMILIES, applicable

__all__ = ["ADOPT_TOOL", "PROPOSE_TOOL", "RETRIEVE_TOOL", "SUPERSEDE_TOOL",
           "call_adopt", "call_propose", "call_propose_withdrawal", "call_retrieve", "call_supersede", "call_withdraw", "session_start"]

RETRIEVE_TOOL = "tanha_retrieve"
PROPOSE_TOOL = "tanha_propose"
ADOPT_TOOL = "tanha_adopt"
SUPERSEDE_TOOL = "tanha_supersede"
_PROPOSE_KEYS = frozenset({"family", "id", "title", "body", "scope", "supersedes"})


class EntryWire(TypedDict):
    id: str
    family: str
    title: str
    body: str
    version: int
    status: str
    scope: str
    # Empty for checked-in entries, versioned by the project repo.
    revision: str
    supersedes: str | None


class ProposalWire(TypedDict):
    status: str
    effect: str
    action: str
    version: int


class ReceiptWire(TypedDict):
    id: str
    scope: str
    commit: str


def _invalid(cause: str) -> TanhaRefusal:
    return TanhaRefusal(TanhaRefusalCode.ENTRY_INVALID, TanhaStage.PROPOSE, cause)


def _text(raw: dict[str, object], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str):
        raise _invalid(f"{key} must be a string")
    return value


def _wire(row: Resolved) -> EntryWire:
    entry = row.entry
    return EntryWire(
        id=entry.id.value, family=entry.family.value, title=entry.title, body=entry.body,
        version=entry.version, status=entry.status.value, scope=row.scope.value,
        revision="" if isinstance(row.revision, CheckedIn) else row.revision.commit,
        supersedes=None if entry.supersedes is None else entry.supersedes.value)


def call_retrieve(home: MemoryHome, sink: ReadSink, raw: dict[str, object]) -> list[EntryWire]:
    if not raw.keys() <= {"family"}:
        raise _invalid("tanha_retrieve takes an optional family")
    families = SESSION_FAMILIES
    if "family" in raw:
        try:
            families = (Family(_text(raw, "family")),)
        except ValueError:
            raise _invalid("family must be standard, contract or taste") from None
    return [_wire(row) for row in applicable(home, sink, families)]


def call_propose(client: ApprovalClient, home: MemoryHome, raw: dict[str, object]) -> ProposalWire:
    if not raw.keys() <= _PROPOSE_KEYS or not (_PROPOSE_KEYS - {"supersedes"}) <= raw.keys():
        raise _invalid("tanha_propose takes family, id, title, body, scope and optional supersedes")
    try:
        scope = Scope(_text(raw, "scope"))
        family = Family(_text(raw, "family"))
        supersedes = raw.get("supersedes")
        draft = Draft(EntryId(_text(raw, "id")), family, _text(raw, "title"), _text(raw, "body"),
                      scope, None if supersedes is None else EntryId(_text(raw, "supersedes")))
    except (ValueError, MemoryEntryInvalid) as error:
        raise _invalid(str(error)) from error
    proposal = propose(client, home, draft)
    return ProposalWire(status="approval_required", effect=proposal.effect,
                        action=proposal.intent["action"], version=proposal.intent["version"])


def call_propose_withdrawal(client: ApprovalClient, home: MemoryHome, raw: dict[str, object]) -> ProposalWire:
    if raw.keys() != {"family", "id", "scope"}:
        raise _invalid("withdrawal proposal takes family, id and scope")
    try:
        family = Family(_text(raw, "family"))
        entry = EntryId(_text(raw, "id"))
        scope = Scope(_text(raw, "scope"))
    except (ValueError, MemoryEntryInvalid) as error:
        raise _invalid(str(error)) from error
    proposal = propose_withdrawal(client, home, family, entry, scope)
    return ProposalWire(status="approval_required", effect=proposal.effect,
                        action=proposal.intent["action"], version=proposal.intent["version"])


def call_withdraw(client: ApprovalClient, home: MemoryHome, raw: dict[str, object]) -> ReceiptWire:
    return _receipt(withdraw(client, home, _effect(raw)))


def _effect(raw: dict[str, object]) -> str:
    if raw.keys() != {"effect"}:
        raise _invalid("takes exactly an effect id")
    return _text(raw, "effect")


def _receipt(receipt: WriteReceipt) -> ReceiptWire:
    return ReceiptWire(id=receipt.id.value, scope=receipt.scope.value, commit=str(receipt.commit))


def call_adopt(client: ApprovalClient, home: MemoryHome, raw: dict[str, object]) -> ReceiptWire:
    return _receipt(adopt(client, home, _effect(raw)))


def call_supersede(client: ApprovalClient, home: MemoryHome, raw: dict[str, object]) -> list[ReceiptWire]:
    return [_receipt(receipt) for receipt in supersede(client, home, _effect(raw))]


def session_start(home: MemoryHome, sink: ReadSink) -> str:
    """Context for a fresh session: applicable standards and taste with their revision, journaled."""
    lines = []
    for row in applicable(home, sink):
        entry = row.entry
        revision = "checked-in" if isinstance(row.revision, CheckedIn) else row.revision.commit[:12]
        lines.append(f"- [{entry.family.value}] {entry.id} v{entry.version} @{revision} ({row.scope.value}): "
                     f"{entry.title}\n  {entry.body}")
    return "Tanha (adopted):\n" + "\n".join(lines) if lines else ""
