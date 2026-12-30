"""Keep each panel's block in the surface graph. The panel's record holds the only copy of its view.

The runtime owns the rows. A call changes only `payload["block"]`, so it cannot move, show, focus or
approve a panel. `BlockStore.take_changes` is the one place events leave this module.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Final, NewType, TypeAlias

from .blocks import (
    BLOCK_SURFACE_PREFIX,
    Answer,
    Applied,
    Block,
    BlockCode,
    BlockEvent,
    BlockId,
    BlockRefused,
    DataChanged,
    MethodName,
    Outcome,
    Panel,
    Pill,
    Refused,
    Request,
    Stage,
    View,
    answered,
    apply,
    decode_answer,
    decode_call,
    misfit,
    new_block,
    project,
    refresh,
    undrafted,
)
from .limits import LIMITS
from .surface_graph import (
    ActorKind,
    SurfaceGraphStore,
    SurfaceIntent,
    SurfaceKind,
    SurfaceRecord,
    SurfaceRole,
    SurfaceVisibility,
    TrustState,
    _utc_now,
)

__all__ = [
    "CORE_PANEL", "PLUGIN_VIEW", "VIEW_RESET", "BlockChange", "BlockStore", "Reply", "SurfaceId", "block_id",
    "decode_json", "first_payload", "is_core_panel", "is_current", "load", "restore", "surface_id",
]

SurfaceId = NewType("SurfaceId", str)
CORE_PANEL: Final = "core_swift"
PLUGIN_VIEW: Final = "plugin_view"
# The start of the note a record keeps when its saved view could not be read.
VIEW_RESET: Final = "block_view_reset"


@dataclass(frozen=True, slots=True)
class BlockChange:
    """One applied change: who made it, the record before it, the block after it, and what happened."""

    actor: ActorKind
    before: SurfaceRecord
    block: Block
    events: tuple[BlockEvent, ...]


@dataclass(frozen=True, slots=True)
class Reply:
    """The answer to one call, and the block after it."""

    block: Block
    answer: Answer


_Step: TypeAlias = Callable[[SurfaceRecord], tuple[SurfaceRecord, Outcome]]


def surface_id(block: BlockId) -> SurfaceId:
    return SurfaceId(f"{BLOCK_SURFACE_PREFIX}{block}")


def block_id(surface: SurfaceId) -> BlockId:
    return BlockId(surface.removeprefix(BLOCK_SURFACE_PREFIX))


def is_core_panel(record: SurfaceRecord) -> bool:
    """Whether the client keeps this record's rows: from the runtime's `swift_panel` action or a plugin's view."""
    return (record.surface_id.startswith(BLOCK_SURFACE_PREFIX) and record.owner_role == "core"
            and record.kind is SurfaceKind.LOCAL_APP
            and record.payload.get("managed_by") in (CORE_PANEL, PLUGIN_VIEW))


def decode_json(text: object) -> object:
    if not isinstance(text, str):
        raise BlockRefused(BlockCode.CALL_NOT_JSON, Stage.DECODE, "A call is sent as JSON text")
    try:
        return json.loads(text)
    except (ValueError, RecursionError) as error:
        raise BlockRefused(BlockCode.CALL_NOT_JSON, Stage.DECODE, f"The call is not JSON: {error}") from error


def load(record: SurfaceRecord) -> Block:
    """The record's rows with its saved view. A record from before 0.0.7 has no block, so it shows every row."""
    return restore(SurfaceId(record.surface_id), record.title, record.to_dict()["payload"])


def restore(surface: SurfaceId, title: str, payload: Mapping[str, object]) -> Block:
    """One saved or published payload: the runtime's rows, with the view beside them."""
    fresh = new_block(block_id(surface), Panel.decode({"title": title, **payload["native_panel"]}))
    if "block" not in payload:
        return fresh
    saved = payload["block"]
    if (not isinstance(saved, Mapping) or saved.keys() != project(fresh).keys()
            or not isinstance(saved["answers"], list)):
        raise BlockRefused(BlockCode.VIEW_CORRUPT, Stage.RESTORE, "The saved block has the wrong fields")
    view = View.decode(saved["view"])
    for part in (view.filter, view.sort):
        if part is not None and (wrong := misfit(fresh, part)) is not None:
            raise BlockRefused(BlockCode.VIEW_CORRUPT, Stage.RESTORE, wrong)
    return replace(fresh, view=view, answers=tuple(map(decode_answer, saved["answers"])),
                   pill=Pill.decode(payload.get("pill")))


def is_current(record: SurfaceRecord) -> bool:
    """Whether the saved block is exactly what this build would save for the record's rows and view."""
    payload = record.to_dict()["payload"]
    if "native_panel" not in payload or "block" not in payload:
        return False
    try:
        return payload["block"] == project(load(record))
    except BlockRefused:
        return False


def _seal(record: SurfaceRecord, block: Block) -> SurfaceRecord:
    """Put the block beside its rows, and refuse text that the graph's secret filter would change."""
    projected = project(block)
    kept = {name: value for name, value in record.to_dict()["payload"].items() if name != "pill"}
    wanted = {"block": projected, **({} if block.pill is None else {"pill": block.pill.to_json()})}
    sealed = replace(record, payload=kept | wanted)
    saved = sealed.to_dict()["payload"]
    if any(saved[name] != value for name, value in wanted.items()):
        raise BlockRefused(BlockCode.TEXT_SECRET, Stage.STORE, "The text looks like it holds a secret")
    return sealed


def first_payload(surface: SurfaceId, title: str, payload: dict[str, object]) -> dict[str, object]:
    """The payload of a panel seen for the first time, with a fresh view."""
    # The graph redacts and trims text as it saves. Building a record first gives the block the saved text.
    record = SurfaceRecord(surface_id=surface, title=title, kind=SurfaceKind.LOCAL_APP, owner_role="core",
                           intent=SurfaceIntent(SurfaceVisibility.VISIBLE, SurfaceRole.POPUP), payload=payload)
    return _seal(record, load(record)).to_dict()["payload"]


class BlockStore:
    """The blocks of one surface graph, and the changes made to them through this object."""

    def __init__(self, graph: SurfaceGraphStore) -> None:
        self.graph = graph
        self._changes: list[BlockChange] = []

    def blocks(self) -> tuple[Block, ...]:
        return tuple(load(record) for record in self.graph.list_surfaces()
                     if is_core_panel(record) and "native_panel" in record.payload)

    def read(self, block: BlockId) -> Block:
        surface = surface_id(block)
        records = {record.surface_id: record for record in self.graph.list_surfaces(include_retired=True)}
        return load(_live(records.get(surface), surface))

    def call(self, surface: SurfaceId, raw: object, *, actor: ActorKind) -> Reply:
        """Answer one `synth.block-call.v1` body. A refusal changes only the block's list of answers."""
        request = Request.decode(raw)

        def step(record: SurfaceRecord) -> tuple[SurfaceRecord, Outcome]:
            before = load(_live(record, surface))
            if _answer(before, request) is not None:
                # The line was read again after a crash, before its position was saved.
                return record, Outcome(before)
            return _attempt(record, before, request)

        after = self._rewrite(surface, actor, step).block
        answer = _answer(after, request)
        assert answer is not None
        return Reply(after, answer)

    def click(self, surface: SurfaceId, text: object) -> Reply:
        """Apply one call the person made in the Mac app. A refusal is saved as its answer, then raised."""
        reply = self.call(surface, decode_json(text), actor=ActorKind.HUMAN)
        if isinstance(reply.answer, Refused):
            raise BlockRefused(reply.answer.code, reply.answer.stage, reply.answer.detail)
        return reply

    def replace_panel(self, surface: SurfaceId, *, title: str, summary: str, payload: dict[str, object]) -> BlockChange:
        """Save new rows and carry the view onto them. Placement, visibility and focus are not touched."""
        def step(record: SurfaceRecord) -> tuple[SurfaceRecord, Outcome]:
            fresh = replace(_live(record, surface), title=title, summary=summary, payload=payload,
                            trust_state=TrustState.COMPILED_ONLY, approved_targets=())
            outcome = Outcome(load(fresh))
            if "block" in record.payload:
                try:
                    outcome = refresh(load(record), outcome.block)
                except BlockRefused as refused:
                    # One unreadable view must not stop every other panel, so the record names what was lost.
                    notes = (*record.diagnostics, f"{VIEW_RESET}:{refused.code.value}")
                    fresh = replace(fresh, diagnostics=notes[-LIMITS.paste_message_parts_max:])
            return _seal(fresh, outcome.block), outcome

        return self._rewrite(surface, ActorKind.AGENT, step)

    def opened(self, record: SurfaceRecord) -> None:
        """RECORD was just registered: its first rows are news to a script like every later one."""
        block = load(record)
        self._changes.append(BlockChange(ActorKind.AGENT, record, block, (DataChanged(block.id, block.data_revision),)))

    def settle_pills(self) -> None:
        """Drop each pill's face that is about older rows, once the scripts had their turn to say a new one."""
        def step(record: SurfaceRecord) -> tuple[SurfaceRecord, Outcome]:
            block = load(_live(record, SurfaceId(record.surface_id)))
            return _seal(record, replace(block, pill=None)), Outcome(block)

        for record in self.graph.list_surfaces():
            if is_core_panel(record) and "pill" in record.payload:
                try:
                    block = load(record)
                except BlockRefused:
                    continue  # Its panel names the fault. No face is read from it.
                if block.pill is None or block.pill.about != block.data_revision:
                    self._rewrite(SurfaceId(record.surface_id), ActorKind.SYSTEM, step)

    def take_changes(self) -> tuple[BlockChange, ...]:
        """Every change with events since the last take, in order. The script host reads them here."""
        taken, self._changes = tuple(self._changes), []
        return taken

    def _rewrite(self, surface: SurfaceId, actor: ActorKind, step: _Step) -> BlockChange:
        # One lock from read to write: two callers cannot both start from the same view.
        with self.graph._locked(write=True):
            records, scenes, revision = self.graph._load_state_unlocked()
            record = _known(records.get(surface), surface)
            after, outcome = step(record)
            if after != record:
                records[surface] = replace(after, version=record.version + 1, updated_at=_utc_now())
                self.graph._save_state_unlocked(records, scenes, revision + 1)
        change = BlockChange(actor, record, outcome.block, outcome.events)
        if change.events:
            self._changes.append(change)
        return change


def _attempt(record: SurfaceRecord, before: Block, request: Request) -> tuple[SurfaceRecord, Outcome]:
    try:
        outcome = apply(before, decode_call(request, data_revision=before.data_revision))
        after = answered(outcome.block, Applied(request.id))
        return _seal(record, after), Outcome(after, outcome.events)
    except BlockRefused as refused:
        kept = undrafted(before) if request.method == MethodName.DRAFT else before
        after = answered(kept, Refused(request.id, refused.code, refused.stage, str(refused)))
        return _seal(record, after), Outcome(after)


def _answer(block: Block, request: Request) -> Answer | None:
    return next((answer for answer in block.answers if answer.call == request.id), None)


def _known(record: SurfaceRecord | None, surface: SurfaceId) -> SurfaceRecord:
    if record is None or not is_core_panel(record):
        raise BlockRefused(BlockCode.BLOCK_MISSING, Stage.FIND, f"No block {block_id(surface)}")
    return record


def _live(record: SurfaceRecord | None, surface: SurfaceId) -> SurfaceRecord:
    known = _known(record, surface)
    if not known.is_live:
        raise BlockRefused(BlockCode.BLOCK_REMOVED, Stage.FIND, f"{block_id(surface)} was removed")
    return known
