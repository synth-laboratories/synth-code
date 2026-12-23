"""The panels of a session in Rex: a floating layer, or a split beside the session's pane.

A claim is recorded before Rex creates anything, and its operation is the key of the creating call. An
unanswered call is therefore repeated safely, and one panel name never gives two panes. No call here
gives a panel the keyboard focus.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum

from . import rex_layout_evidence
from .block_document import BlockDocument
from .companion import panels, registration
from .companion.state import Session
from .companion.storage import key
from .limits import LIMITS
from .omission import clip_chars
from .rex_actions import Choice, Item, RexActionRefused
from .rex_block_host import BLOCK_CREATOR, BLOCK_FLAVOR, drawn_by_all, options
from .rex_client_ops import TERMINAL_BLOCK_CREATOR
from .rex_layers import Bounds, RexLayerClient, RexLayerError, SplitDirection, SplitSide
from .rex_layout_evidence import Kept
from .rex_scope import Scope
from .rex_view import build_new_split_payload
from .surface_runtime import refresh_session_panels

__all__ = ["HANDLERS", "OPENS", "Anchor", "Panel", "Program", "Seen", "Side", "anchor_of", "block_items", "default_side",
           "display_command", "document_of", "find_panel", "listing", "move", "open_named", "operation_of", "panel_items", "place", "result_selected",
           "to_terminal", "waiting_question"]

LABEL = "Synth Code · "
_LABELS = (LABEL, "Side Angel · ")  # The second is on the panes that 0.0.6 opened.
_BOUNDS = Bounds(0.52, 0.06, 0.45, 0.5)
_CREATORS = (TERMINAL_BLOCK_CREATOR, BLOCK_CREATOR)
Values = Mapping[str, str | float | bool]
Program = Callable[[Session, str], list[str]]


class Side(StrEnum):
    FLOAT = "float"
    RIGHT = "right"
    LEFT = "left"
    ABOVE = "above"
    BELOW = "below"


class Seen(StrEnum):
    FLOATING = "floating"
    MINIMIZED = "minimized"
    SPLIT = "split"
    DETACHED = "detached"
    CLOSED = "closed"
    IN_DOUBT = "in_doubt"


@dataclass(frozen=True, slots=True)
class Anchor:
    session: str
    block: str
    host: str

    def to_json(self) -> dict[str, str]:
        return {"session": self.session, "block": self.block, "host": self.host}


@dataclass(frozen=True, slots=True)
class Panel:
    """What Rex shows for one recorded panel now. Nothing here is remembered from an earlier call."""

    name: str
    session: str
    child: str | None
    seen: Seen
    layer: str | None = None
    window: str | None = None
    bounds: tuple[float, ...] = ()
    focused: bool = False
    holder: str | None = None  # the Rex client that claimed the pane; None when nobody has

    def to_json(self) -> dict[str, object]:
        return {"name": self.name, "session": self.session, "block": self.child, "state": self.seen.value,
                "bounds": list(self.bounds), "focused": self.focused}


def _refuse(code: str, detail: str, cause: object = None) -> RexActionRefused:
    return RexActionRefused(code, "panel", detail, cause=None if cause is None else str(cause))


def _locate(rex: RexLayerClient, name: str, session: str, child: str) -> Panel:
    for window in rex.session_view(session)["windows"]:
        for layer in window["layers"]:
            if all(block["block_id"] != child for block in layer["blocks"]):
                continue
            here = {"window": window["window_id"], "focused": window.get("focused_block_id") == child}
            if layer["kind"] != "floating":
                return Panel(name, session, child, Seen.SPLIT, **here)
            seen = Seen.MINIMIZED if layer.get("state") == "minimized" else Seen.FLOATING
            return Panel(name, session, child, seen, layer["layer_id"], bounds=tuple(layer["bounds"]), **here)
    return Panel(name, session, child, Seen.DETACHED)


def _labels(name: str) -> tuple[str, ...]:
    return tuple(label + name for label in _LABELS)


def _panel(rex: RexLayerClient, name: str, receipt: Mapping[str, object]) -> Panel:
    """The recorded pane, if it is still the one that was created: same host, same maker, same label."""
    anchor = receipt["anchor"]
    if receipt["status"] != "created":
        return Panel(name, anchor["session"], None, Seen.IN_DOUBT)
    child = str(receipt["child"])
    row = next((b for b in rex.list_blocks(anchor["session"]) if b.block_id == child), None)
    if row is None:
        return Panel(name, anchor["session"], child, Seen.CLOSED)
    if row.host_id != anchor["host"] or row.creator_name not in _CREATORS or row.label not in _labels(name):
        raise _refuse("panel_replaced", f"The pane recorded for {name} is not that panel any more")
    return replace(_locate(rex, name, anchor["session"], child), holder=row.owner)


def _receipts(session: Session) -> dict[str, dict]:
    _, data = session.snapshot()
    return {name: row["rex"] for name, row in data.get("blocks", {}).items() if row["target"] == "rex" and row.get("rex")}


def listing(session: Session, rex: RexLayerClient, rex_session: str) -> list[Panel]:
    """Panels of this Synth Code session that live in this Rex session."""
    return [_panel(rex, name, receipt) for name, receipt in _receipts(session).items()
            if receipt["anchor"]["session"] == rex_session]


def find_panel(session: Session, rex: RexLayerClient, name: str, rex_session: str) -> Panel:
    receipt = _receipts(session).get(name)
    if receipt is None:
        raise _refuse("panel_missing", f"There is no Rex panel named {name}")
    if receipt["anchor"]["session"] != rex_session:
        raise _refuse("panel_elsewhere", f"{name} belongs to another Rex session")
    return _panel(rex, name, receipt)


def display_command(session: Session, name: str) -> list[str]:
    client = session.client
    return [str(registration.executable()), "--offline", "--state", str(client.state.resolve()), "--workspace",
            str(session.local.workspace), "--run", client.run, "side-angel", "display", "--block", name]


def _create_block(rex: RexLayerClient, native: Mapping[str, str], name: str, receipt: Mapping[str, object]) -> str | None:
    """The panel as a block of its own, without a terminal. None when this Rex, or an app in front of it, cannot."""
    if BLOCK_FLAVOR not in rex.schema().block_flavors.get(BLOCK_CREATOR, ()):
        return None
    anchor, side = receipt["anchor"], Side(receipt["side"])
    # Everybody is listed, because a call that names the session joins it and would find itself there.
    if not drawn_by_all(rex.call("client.list", {}).get("clients"), anchor["session"]):
        return None
    layout = {"block": {"flavor": BLOCK_FLAVOR, "label": LABEL + name, "options": dict(native)}}
    made = f"block-{receipt['operation']}"
    try:
        if side is Side.FLOAT:
            window = rex.describe_block(anchor["session"], anchor["block"]).block.window_id
            ids = rex.open_floating_layer(anchor["session"], _BOUNDS, layout=layout, focus=False, window_id=window,
                                          idempotency_key=made).block_ids
        else:
            direction, where = _AXES[side]
            ids = rex.call("session.new_split", {
                "session_id": anchor["session"], "anchor_id": anchor["block"], "direction": direction.value,
                "side": where.value, "layout": layout, "focus": False, "idempotency_key": made,
            }, session_id=anchor["session"]).get("block_ids")
    except RexLayerError as error:
        # Rex made nothing: the plugin is starting, or it failed. Another refusal or a lost answer does not say that.
        if "block_unavailable" in (error.code, *re.findall(r"code=(\w+)", str(error))):
            return None
        raise
    return _only(ids, name)


def _create(rex: RexLayerClient, command: list[str], name: str, receipt: Mapping[str, object], server: str | None) -> str:
    """One pane for one operation. The same receipt always reaches the same pane."""
    anchor, side = receipt["anchor"], Side(receipt["side"])
    label, operation = LABEL + name, str(receipt["operation"])
    env = None if server is None else {"REX_SERVER": server}
    if side is Side.FLOAT:
        ids = rex.open_floating_layer(
            anchor["session"], _BOUNDS, command=command, label=label, shell="none", env=env, focus=False,
            window_id=rex.describe_block(anchor["session"], anchor["block"]).block.window_id,
            idempotency_key="panel-" + operation).block_ids
    else:
        payload = build_new_split_payload(anchor["block"], command, direction=side.value, label=label, focus=False,
                                          idempotency_key="panel-" + operation)
        if env is not None:
            payload["layout"]["block"]["options"]["env"] = env
        ids = rex.call("session.new_split", {"session_id": anchor["session"]} | payload,
                       session_id=anchor["session"]).get("block_ids")
    return _only(ids, name)


def to_terminal(session: Session, name: str, block: str, rex: RexLayerClient, server: str,
                program: Program = display_command) -> bool:
    """Put the terminal pane where our own block is, for somebody who cannot see the block. False when it is not there.

    The view stays: filter, order and selection belong to the table, not to a pane. A detached block is in no place.
    """
    before = _receipts(session).get(name)
    if before is None or before["status"] != "created" or before["child"] != block:
        return False
    panel = _panel(rex, name, before)
    if panel.seen in (Seen.CLOSED, Seen.DETACHED):
        return False

    def record(old: Mapping[str, object], new: Mapping[str, object]) -> None:
        def write(data, head, now):
            row = panels._block(data, name)
            if row.get("rex") != old:
                raise ValueError("split_receipt_changed")
            row["rex"] = new
            return new

        session.apply(write)  # a new turn moves nothing: the receipt itself says whose pane this is

    # The new pane waits for its receipt, and the old block still shows the table if Rex makes nothing.
    moving = {field: value for field, value in before.items() if field != "child"} | {"status": "in_doubt"}
    payload = build_new_split_payload(block, program(session, name), direction=Side.RIGHT.value, label=LABEL + name,
                                      focus=panel.focused, idempotency_key="terminal-" + key([block, session.clock()]))
    payload["layout"]["block"]["options"]["env"] = {"REX_SERVER": server}
    record(before, moving)
    try:
        ids = rex.call("session.new_split", {"session_id": panel.session} | payload, session_id=panel.session).get("block_ids")
        after = moving | {"child": _only(ids, name), "status": "created"}
    except (OSError, ValueError, RexLayerError):
        record(moving, before)
        raise
    record(moving, after)
    rex.call("block.close", {"session_id": panel.session, "block_id": block}, session_id=panel.session)
    return True


def _only(ids: object, name: str) -> str:
    if not isinstance(ids, (list, tuple)) or len(ids) != 1 or type(ids[0]) is not str:
        raise _refuse("panel_in_doubt", f"Rex did not name the pane it created for {name}")
    return ids[0]


def _unrecorded(rex: RexLayerClient, name: str, receipt: Mapping[str, object]) -> str | None:
    """The pane of a claim whose answer was lost. Rex forgets creation keys when its server restarts."""
    anchor = receipt["anchor"]
    found = [b.block_id for b in rex.list_blocks(anchor["session"])
             if b.label in _labels(name) and b.creator_name in _CREATORS and b.host_id == anchor["host"]]
    if len(found) > 1:
        raise _refuse("panel_ambiguous", f"Rex shows {len(found)} panes for {name}")
    return found[0] if found else None


def default_side(rex: RexLayerClient) -> Side:
    return Side.FLOAT if "session.new_layer" in rex.schema().methods else Side.RIGHT


def needs_to_open(rex: RexLayerClient, side: object) -> str:
    """The method that makes a pane on this side. With no side given, this server's own default."""
    return "session.new_layer" if Side(side or default_side(rex)) is Side.FLOAT else "session.new_split"


def place(session: Session, name: str, command: list[str], anchor: Anchor, rex: RexLayerClient, side: Side, epoch: str, *,
          server: str | None = None, unchanged: Callable[[], bool] = lambda: True, operation: str | None = None,
          native: Mapping[str, str] | None = None) -> dict[str, object]:
    """Claim, create, record. A panel that is open stays where it is. A new claim takes the caller's key, if any.

    ``native`` is what our own Rex block needs to show this panel. Without it, the panel is a program in a terminal.
    """
    before = _receipts(session).get(name)
    if before is not None and before["status"] == "created" and _panel(rex, name, before).seen is not Seen.CLOSED:
        return before
    # What can fail without asking Rex to create a pane fails before the claim.
    rex.require_methods(needs_to_open(rex, side))

    def claim(data, head, now):
        row = panels._block(data, name)
        # An unanswered claim keeps its operation, and so does one that another process just made.
        if row.get("rex") != before or before is not None and before["status"] != "created":
            return row["rex"]
        if row["epoch"] != head.epoch or row["target"] != "rex":
            raise ValueError("block_changed")
        made = operation or key([head.scope, name, anchor.to_json(), side.value, before and before["child"], now])
        row["rex"] = {"operation": made, "anchor": anchor.to_json(), "side": side.value,
                      "status": "in_doubt", "at": now}
        return row["rex"]

    receipt = session.apply(claim, expected=epoch)
    if receipt["status"] == "created":
        return receipt
    if not unchanged():
        raise _refuse("rex_anchor_changed", "The session's pane changed while the panel opened")
    child = (_unrecorded(rex, name, receipt) or (None if native is None else _create_block(rex, native, name, receipt))
             or _create(rex, command, name, receipt, server))

    def record(data, head, now):
        row = panels._block(data, name)
        if row.get("rex") != receipt:
            raise ValueError("split_receipt_changed")
        row["rex"] = receipt | {"child": child, "status": "created"}
        return row["rex"]

    return session.apply(record, expected=epoch)


_AXES = {Side.LEFT: (SplitDirection.HORIZONTAL, SplitSide.BEFORE), Side.RIGHT: (SplitDirection.HORIZONTAL, SplitSide.AFTER),
         Side.ABOVE: (SplitDirection.VERTICAL, SplitSide.BEFORE), Side.BELOW: (SplitDirection.VERTICAL, SplitSide.AFTER)}


def anchor_of(rex: RexLayerClient, block: str, session: str | None = None) -> Anchor:
    """A pane in a window of this server. A detached or unknown pane anchors nothing."""
    if session is None:
        session = rex.resolve_one_target("block", block).session_id
    row = rex.describe_block(session, block).block
    if not session or not row.host_id or not row.is_placed:
        raise _refuse("pane_unavailable", "This pane is not in a Rex window")
    return Anchor(session, block, row.host_id)


def move(rex: RexLayerClient, panel: Panel, anchor: str, side: Side, share: float | None = None) -> None:
    """Put a panel beside another pane. ``share`` is the panel's part of the split; Rex counts the first half's."""
    direction, where = _AXES[side]
    ratio = share if share is None or where is SplitSide.BEFORE else 1 - share
    rex.attach_detached_block(panel.session, panel.child, anchor, direction=direction, side=where, ratio=ratio)


def operation_of(session: Session, name: str) -> str | None:
    """The key that made this panel's pane, or that is still trying to. None when Rex was never asked."""
    receipt = _receipts(session).get(name)
    return None if receipt is None else str(receipt["operation"])


def waiting_question(session: Session, values: Values) -> str:
    head, data = session.snapshot()
    now = int(session.clock())
    waiting = tuple(Item(uid, clip_chars(str(row["prompt"]), LIMITS.rex_pick_choice_chars_max)) for uid, row in data.get("questions", {}).items()
                    if panels.questions.state(row, head, now) in ("waiting", "deferred"))
    if "question" in values:
        return str(values["question"])
    if not waiting:
        raise _refuse("nothing_to_choose", "No question is waiting")
    if len(waiting) > 1:
        raise RexActionRefused("choice_required", "arguments", "Question", choice=Choice("question", "Question", waiting))
    return waiting[0].id


def result_selected(session: Session) -> bool:
    """A result of the last search of this turn, whatever became of its file."""
    head, data = session.snapshot()
    return data.get("search_by_role", {}).get("owner", {}).get("epoch") == head.epoch


def _name_of(document: str) -> str:
    """One pane name for one block, short enough for a panel."""
    plain = re.fullmatch(r"[a-zA-Z0-9_.-]{1,48}", document) is not None
    return "panel-" + (document if plain else key(document)[:16])


def _published(session: Session) -> tuple[BlockDocument, ...]:
    """The blocks as they are now. This runs the person's script where the terminal runs it, and takes no panel."""
    return () if refresh_session_panels(session.client) is None else panels.published(session)


def document_of(session: Session, name: str) -> str | None:
    """The block that a pane of this name shows, if the session still has it."""
    return next((found.id for found in _published(session) if _name_of(found.id) == name), None)


def _drop_stale(session: Session, rex: RexLayerClient, name: str, keep: Kept | None) -> None:
    """A closed panel of an earlier turn blocks its own name. An open one is left alone, and a pinned one is too
    unless this opening brings its own pin."""
    head, data = session.snapshot()
    row = data.get("blocks", {}).get(name)
    if (row is None or row["target"] != "rex" or row["epoch"] == head.epoch or "pin" in row and keep is None or not row.get("rex")
            or _panel(rex, name, row["rex"]).seen is not Seen.CLOSED):
        return
    report = panels.inspect(session, name)
    panels.command(session, panels.Command(action="dismiss", block=name, epoch=report["epoch"], frame=report["frame"]))


def open_named(scope: Scope, session: Session, name: str, kind: str, question: str | None, side: Side, *,
               program: Program = display_command, operation: str | None = None, keep: Kept | None = None,
               document: str | None = None) -> None:
    """Open one named panel beside the session's pane, or finish an opening whose answer was lost.

    ``keep`` pins a comparison from its first frame, so it never shows the selection of the moment.
    """
    rex, here = scope.rex, scope.place
    try:
        _drop_stale(session, rex, name, keep)
        head, _ = session.snapshot()
        if keep is None:
            panels.command(session, panels.Command(action="open", block=name, panel=kind, question=question,
                                                   document=document, target="rex", epoch=head.epoch))
        else:
            rex_layout_evidence.pin(session, name, keep)
        place(session, name, program(session, name), anchor_of(rex, here.block, here.session), rex, side, head.epoch,
              server=here.server, operation=operation, native=options(session, name) if kind == "script" else None)
    except ValueError as error:
        if isinstance(error, (RexActionRefused, RexLayerError)):
            raise
        raise _refuse("panel_refused", f"{name} did not open", error) from error


def open_panel(scope: Scope, values: Values) -> dict[str, object]:
    rex, kind = scope.rex, str(values["panel"])
    side = Side(values["place"]) if "place" in values else default_side(rex)
    with scope.session() as session:
        question = waiting_question(session, values) if kind == "question" else None
        name = str(values.get("name") or (kind if question is None else f"question-{question[:8]}"))
        open_named(scope, session, name, kind, question, side)
        return {"panel": find_panel(session, rex, name, scope.place.session).to_json()}


def _open_as(scope: Scope, session: Session, name: str, kind: str, values: Values, program: Program,
             document: str | None = None) -> dict[str, object]:
    side = Side(values["place"]) if "place" in values else default_side(scope.rex)
    open_named(scope, session, name, kind, None, side, program=program, document=document)
    return {"panel": find_panel(session, scope.rex, name, scope.place.session).to_json()}


def open_result(scope: Scope, values: Values, program: Program = display_command) -> dict[str, object]:
    with scope.session() as session:
        if not result_selected(session):
            raise _refuse("nothing_to_choose", "No search result is selected")
        return _open_as(scope, session, "result", "excerpt", values, program)


def open_block(scope: Scope, values: Values, program: Program = display_command) -> dict[str, object]:
    with scope.session() as session:
        document = str(values["block"])
        if document not in {found.id for found in _published(session)}:
            raise _refuse("block_missing", f"There is no table or chart named {document}")
        return _open_as(scope, session, _name_of(document), "script", values, program, document)


def block_items(scope: Scope) -> tuple[Item, ...]:
    with scope.session() as session:
        return tuple(Item(found.id, clip_chars(found.title, LIMITS.rex_pick_choice_chars_max), found.state.text(datetime.now(UTC)))
                     for found in _published(session))


def list_panels(scope: Scope, values: Values) -> dict[str, object]:
    with scope.session() as session:
        return {"panels": [panel.to_json() for panel in listing(session, scope.rex, scope.place.session)]}


def panel_items(scope: Scope) -> tuple[Item, ...]:
    with scope.session() as session:
        return tuple(Item(p.name, p.name, p.seen.value) for p in listing(session, scope.rex, scope.place.session))


def _change(scope: Scope, values: Values, needed: tuple[Seen, ...], act: Callable[[Panel], object]) -> dict[str, object]:
    """Read the pane, act on it, and answer with what Rex shows afterwards."""
    with scope.session() as session:
        panel = find_panel(session, scope.rex, str(values["name"]), scope.place.session)
        if panel.seen not in needed:
            raise _refuse("panel_state", f"{panel.name} is {panel.seen.value}")
        act(panel)
        return {"panel": find_panel(session, scope.rex, panel.name, scope.place.session).to_json()}


def minimize(scope: Scope, values: Values) -> dict[str, object]:
    return _change(scope, values, (Seen.FLOATING, Seen.MINIMIZED),
                   lambda p: scope.rex.set_floating_layer_state(p.session, p.layer, "minimized"))


def restore(scope: Scope, values: Values) -> dict[str, object]:
    return _change(scope, values, (Seen.FLOATING, Seen.MINIMIZED),
                   lambda p: scope.rex.set_floating_layer_state(p.session, p.layer, "normal"))


def resize(scope: Scope, values: Values) -> dict[str, object]:
    bounds = Bounds(*(float(values[name]) for name in ("x", "y", "width", "height")))
    return _change(scope, values, (Seen.FLOATING,), lambda p: scope.rex.resize_floating_layer(p.session, p.layer, bounds))


def order(scope: Scope, values: Values) -> dict[str, object]:
    move = scope.rex.raise_floating_layer if values["to"] == "front" else scope.rex.lower_floating_layer
    return _change(scope, values, (Seen.FLOATING,), lambda p: move(p.session, p.layer))


def detach(scope: Scope, values: Values) -> dict[str, object]:
    return _change(scope, values, (Seen.FLOATING, Seen.MINIMIZED, Seen.SPLIT, Seen.DETACHED),
                   lambda p: scope.rex.detach_block(p.session, p.child))


def attach(scope: Scope, values: Values) -> dict[str, object]:
    """Float a panel, dock it, or put a detached one back. The same pane moves; nothing starts again."""
    rex = scope.rex
    side = Side(values["place"]) if "place" in values else default_side(rex)
    if side is Side.FLOAT:
        rex.require_methods("session.float_block")

    def act(panel: Panel) -> None:
        if side is not Side.FLOAT:
            return move(rex, panel, scope.place.block, side)
        if panel.seen is Seen.DETACHED:  # Rex floats only a pane that is in a window's layout
            move(rex, panel, scope.place.block, Side.RIGHT)
        if panel.seen in (Seen.DETACHED, Seen.SPLIT):
            rex.float_existing_block(panel.session, panel.child, _BOUNDS)

    return _change(scope, values, (Seen.DETACHED, Seen.SPLIT, Seen.FLOATING, Seen.MINIMIZED), act)


def pin(scope: Scope, values: Values) -> dict[str, object]:
    with scope.session() as session:
        name = str(values["name"])
        find_panel(session, scope.rex, name, scope.place.session)
        report = panels.inspect(session, name)
        # Without a side to end on this is a switch. A replayed step names the side, so it never flips it back.
        if values.get("pinned") is report["pinned"]:
            return {"name": name, "pinned": report["pinned"]}
        action = "follow" if report["pinned"] else "pin"
        try:
            report = panels.command(session, panels.Command(action=action, block=name, epoch=report["epoch"],
                                                            frame=report["frame"]))
        except ValueError as error:
            raise _refuse("panel_refused", f"{name} did not change", error) from error
        return {"name": name, "pinned": report["pinned"]}


def close(scope: Scope, values: Values) -> dict[str, object]:
    """Hand the call back: Rex holds a closed pane only for the client that closed it."""
    field = scope.rex.schema().undo_close_field
    if field is None:
        raise _refuse("undo_close_unavailable", "This Rex server cannot undo a close")
    with scope.session() as session:
        panel = find_panel(session, scope.rex, str(values["name"]), scope.place.session)
        if panel.seen not in (Seen.FLOATING, Seen.MINIMIZED, Seen.SPLIT):
            raise _refuse("panel_state", f"{panel.name} is {panel.seen.value}")
        return {"call": {"method": "block.close", "args": {
            "session_id": panel.session, "block_id": panel.child, field.value: field.held()}}}


def reopen(scope: Scope, values: Values) -> dict[str, object]:
    with scope.session() as session:
        if all(p.seen is not Seen.CLOSED for p in listing(session, scope.rex, scope.place.session)):
            raise _refuse("nothing_to_reopen", "No panel is closed")
    return {"call": {"method": "client.undo_close", "args": {}}}


OPENS = frozenset({"synth_code_panel_open", "synth_code_result_open", "synth_code_block_open"})
HANDLERS: Mapping[str, Callable[[Scope, Values], dict[str, object]]] = {
    "synth_code_panel_open": open_panel, "synth_code_panel_list": list_panels,
    "synth_code_result_open": open_result, "synth_code_block_open": open_block,
    "synth_code_panel_minimize": minimize, "synth_code_panel_restore": restore, "synth_code_panel_resize": resize,
    "synth_code_panel_order": order, "synth_code_panel_detach": detach, "synth_code_panel_attach": attach,
    "synth_code_panel_pin": pin, "synth_code_panel_close": close, "synth_code_panel_reopen": reopen,
}
