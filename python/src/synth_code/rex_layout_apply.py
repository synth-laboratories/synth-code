"""Save, preview, apply, restore, disable and delete a named Rex layout.

Applying reuses each panel that is open, opens the missing ones and never touches a pane that is not a
panel of this session. The receipt is written first: it holds where every panel was, and the key of each
pane that will be made. Restoring closes a pane only when it still carries that key. Nothing here gives a
panel the keyboard focus, or moves the pane that has it. Evidence that the person chose is never replaced.
"""
from __future__ import annotations

import secrets
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import assert_never

from . import rex_layout_evidence, rex_layout_view, rex_panels
from .companion import evidence as evidence_store
from .companion.state import Session
from .companion.storage import exclusive, key
from .rex_action_file import load_user
from .rex_actions import Item, RexActionRefused
from .rex_layers import RexLayerError, RexTransportError
from .rex_layout_evidence import Kept, Shown
from .rex_layouts import (
    Detached,
    Fault,
    Floating,
    Layout,
    LayoutName,
    Moved,
    Opened,
    Operation,
    PanelKind,
    PanelName,
    Placed,
    Receipt,
    Split,
    Spot,
    Tab,
    delete,
    folder,
    layout_name,
    load,
    names,
    read_receipt,
    refuse,
    same,
    save,
    spot_json,
    write_receipt,
)
from .rex_own_window import move_to_own_window
from .rex_panels import Panel, Program, Seen, Side, display_command
from .rex_scope import Scope

__all__ = ["HANDLERS", "Desk", "Did", "Step", "apply_layout", "delete_layout", "disable_layout", "layout_items",
           "restore_layout", "saved"]

Values = Mapping[str, str | float | bool]
# Rex refused these outright. Any other lost or odd answer may still take effect.
_REFUSED_BY_REX = "rex_api_error"
# Where a floating panel goes on a server that cannot float a pane.
_NOT_FLOATED = Split(Side.RIGHT, 0.5, None)
_FLOATS = frozenset({"session.float_block", "session.resize_layer", "session.set_layer_state"})


class Step(StrEnum):
    """What applying will do to one panel."""

    KEEP = "keep"
    MOVE = "move"
    OPEN = "open"
    NOTHING_TO_SHOW = "nothing_to_show"


class Did(StrEnum):
    """What restoring did to one panel."""

    KEPT = "kept"
    MOVED = "moved"
    CLOSED = "closed"
    ALREADY_CLOSED = "already_closed"
    IN_OTHER_WINDOW = "in_other_window"
    NEIGHBOUR_CLOSED = "neighbour_closed"
    NOT_OURS = "not_ours"
    HELD_BY_ANOTHER_CLIENT = "held_by_another_client"


@dataclass(frozen=True, slots=True)
class Look:
    """One reading of Rex: the panels of this session, where each one is, and the pane that takes typing."""

    panels: Mapping[PanelName, Panel]
    spots: Mapping[PanelName, Spot]
    focus: str


@dataclass(frozen=True, slots=True)
class Planned:
    name: PanelName
    kind: PanelKind
    step: Step
    spot: Spot
    now: Spot | None = None
    question: str | None = None
    floats: bool = True  # False when the layout asks for a floating panel and this server has none
    pin: Shown = Shown.NONE
    keep: Kept | None = None  # the pin itself, when there is one to make

    def to_json(self) -> dict[str, object]:
        return {"panel": self.name, "step": self.step.value, "to": spot_json(self.spot), "floating_offered": self.floats,
                "now": None if self.now is None else spot_json(self.now), "pin": self.pin.value}


@dataclass(frozen=True, slots=True)
class Plan:
    steps: tuple[Planned, ...]
    evidence: Shown

    @property
    def changes(self) -> bool:
        return self.evidence is Shown.SHOW or any(
            step.step in (Step.MOVE, Step.OPEN) or step.keep is not None for step in self.steps)


@dataclass(frozen=True, slots=True)
class Desk:
    """One Synth Code session in one Rex session, and the program its panels run."""

    scope: Scope
    session: Session
    owner: str
    program: Program = display_command

    @classmethod
    @contextmanager
    def of(cls, scope: Scope, program: Program = display_command) -> Iterator[Desk]:
        """One layout change at a time for one session. The owner outlives a runtime and a Rex restart."""
        with scope.session() as session:
            head, _ = session.snapshot()
            owner = key([scope.place.session, head.project, head.run])
            with exclusive(folder(), "applied-" + owner):
                yield cls(scope, session, owner, program)

    def look(self, order: Sequence[PanelName] = ()) -> Look:
        rex, here = self.scope.rex, self.scope.place
        found, view = rex_panels.listing(self.session, rex, here.session), rex.session_view(here.session)
        return Look({PanelName(p.name): p for p in found}, rex_layout_view.spots(view, here.block, found, order),
                    rex_layout_view.focus(view))

    def put(self, name: PanelName, spot: Spot, order: Sequence[PanelName]) -> bool:
        """Move one open panel, unless it is there already."""
        rex, look = self.scope.rex, self.look(order)
        panel, now = look.panels[name], look.spots[name]
        if same(now, spot):
            return False
        match spot:
            case Detached():
                rex.detach_block(panel.session, panel.child)
            case Split(side, share, beside):
                if beside is not None and not isinstance(look.spots.get(beside), Split):
                    raise refuse(Fault.NEIGHBOUR, f"{name} goes beside {beside}, which is not a split here")
                anchor = self.scope.place.block if beside is None else look.panels[beside].child
                rex_panels.move(rex, panel, anchor, side, share)
            case Tab():
                move_to_own_window(rex, panel)
            case Floating():
                self._float(panel, now, spot)
            case _:
                assert_never(spot)
        return True

    def _float(self, panel: Panel, now: Spot, spot: Floating) -> None:
        rex, layer = self.scope.rex, panel.layer
        if not isinstance(now, Floating):
            if not isinstance(now, Split):
                rex_panels.move(rex, panel, self.scope.place.block, Side.RIGHT)
            layer = rex.float_existing_block(panel.session, panel.child, spot.bounds).layer_id
        else:
            if now.minimized:
                rex.set_floating_layer_state(panel.session, layer, "normal")
            if not same(Floating(now.bounds, spot.minimized), spot):
                rex.resize_floating_layer(panel.session, layer, spot.bounds)
        if spot.minimized:
            rex.set_floating_layer_state(panel.session, layer, "minimized")

    def close(self, panel: Panel) -> None:
        self.scope.rex.call("block.close", {"session_id": panel.session, "block_id": panel.child}, session_id=panel.session)

    def undo(self, rows: Sequence[Moved | Opened]) -> list[tuple[PanelName, Did]]:
        """Close what was opened, then put back what was moved. What a person closed or took away stays so."""
        report: list[tuple[PanelName, Did]] = []
        for row in rows:
            if isinstance(row, Opened):
                report.append((row.name, self._close_own(row)))
        order = tuple(row.name for row in rows if isinstance(row, Moved))
        for row in rows:
            if isinstance(row, Moved):
                report.append((row.name, self._put_back(row, order)))
        return report

    def _put_back(self, row: Moved, order: Sequence[PanelName]) -> Did:
        look = self.look(order)
        if row.name not in look.spots:
            panel = look.panels.get(row.name)
            return Did.ALREADY_CLOSED if panel is None or panel.seen is Seen.CLOSED else Did.IN_OTHER_WINDOW
        if look.panels[row.name].holder is not None:
            return Did.HELD_BY_ANOTHER_CLIENT
        beside = row.spot.beside if isinstance(row.spot, Split) else None
        if beside is not None and not isinstance(look.spots.get(beside), Split):
            return Did.NEIGHBOUR_CLOSED
        return Did.MOVED if self.put(row.name, row.spot, order) else Did.KEPT

    def return_focus(self, had: str, before: str) -> bool:
        """Focus stays where it was. When that pane is gone, it goes back to the one that had it before the layout."""
        placed = {row.block_id for row in self.scope.rex.list_blocks(self.scope.place.session) if row.is_placed}
        target = had if had in placed else before
        if target not in placed or self.look().focus == target:
            return False
        self.scope.rex.call("session.focus_block", {"session_id": self.scope.place.session, "block_id": target},
                            session_id=self.scope.place.session)
        return True

    def _close_own(self, row: Opened) -> Did:
        panel = self.look().panels.get(row.name)
        if panel is None or panel.seen is Seen.CLOSED:
            return Did.ALREADY_CLOSED
        if rex_panels.operation_of(self.session, row.name) != row.operation:
            return Did.NOT_OURS
        if panel.holder is not None:
            return Did.HELD_BY_ANOTHER_CLIENT
        if panel.seen is Seen.IN_DOUBT:
            raise refuse(Fault.IN_DOUBT, f"Rex has not confirmed the pane of {row.name}")
        self.close(panel)
        return Did.CLOSED


def _question(desk: Desk) -> str | None:
    """The one question that waits, or None. Two are never guessed between."""
    try:
        return rex_panels.waiting_question(desk.session, {})
    except RexActionRefused as error:
        if error.choice is None:
            return None
        raise refuse(Fault.QUESTION, "More than one question is waiting; open the one you want first") from error


def _comparison_shown(desk: Desk) -> bool:
    """The selected evidence of this turn, if its source is still there and unchanged."""
    head, data = desk.session.snapshot()
    selected = data.get("selected", {})
    if selected.get("epoch") != head.epoch:
        return False
    try:
        evidence_store.open_ref(desk.session.local, selected.get("ref"))
    except (ValueError, OSError):
        return False
    return True


def _to_open(desk: Desk, name: PanelName, kind: PanelKind, pin: Shown, evidence: Shown) -> tuple[Step, str | None]:
    match kind:
        case PanelKind.QUESTION:
            question = _question(desk)
            return Step.NOTHING_TO_SHOW if question is None else Step.OPEN, question
        case PanelKind.COMPARISON:
            # A panel that lost its pinned evidence stays closed: other evidence in it would mislead.
            if pin is Shown.NONE:
                there = evidence is Shown.SHOW or _comparison_shown(desk)
            else:
                there = pin is Shown.SHOW
            return Step.OPEN if there else Step.NOTHING_TO_SHOW, None
        case PanelKind.EXCERPT:
            return Step.OPEN if rex_panels.result_selected(desk.session) else Step.NOTHING_TO_SHOW, None
        case PanelKind.SCRIPT:
            there = rex_panels.document_of(desk.session, name) is not None
            return Step.OPEN if there else Step.NOTHING_TO_SHOW, None
        case _:
            assert_never(kind)


def _methods(step: Planned) -> Iterator[str]:
    """The Rex methods one step needs, so that a missing one is refused before anything moves."""
    if step.step not in (Step.MOVE, Step.OPEN):
        return
    match step.spot:
        case Detached():
            yield "session.detach_block"
        case Split():
            yield "session.move_block"
        case Tab():
            yield from ("session.new_window", "session.move_block", "block.close")
        case Floating():
            yield from _FLOATS
        case _:
            assert_never(step.spot)


def _pin(desk: Desk, placed: Placed, shown: bool, now: Mapping[str, Kept], made: Mapping[str, Kept]) -> Shown:
    """A pin that a closed panel left behind is nobody's choice any more, so only a shown one counts."""
    name = placed.name
    return rex_layout_evidence.settle(desk.session, placed.pin, now.get(name) if shown else None, made.get(name))


def _plan(desk: Desk, layout: Layout, look: Look, earlier: Receipt | None) -> Plan:
    """Every refusal that can be known without changing anything."""
    _, data = desk.session.snapshot()
    showed, made = (None, {}) if earlier is None else (earlier.showed, dict(earlier.pins))
    follows = rex_layout_evidence.settle(desk.session, layout.evidence, rex_layout_evidence.selected(desk.session), showed)
    pinned = rex_layout_evidence.pins(desk.session)
    offered = _FLOATS <= set(desk.scope.rex.schema().methods)
    steps: list[Planned] = []
    shown: set[PanelName] = set()
    for placed in layout.panels:
        name, row = placed.name, data.get("blocks", {}).get(placed.name)
        if row is not None and (row["target"] != "rex" or row["panel"] != placed.kind):
            raise refuse(Fault.KIND, f"{name} is already a {row['panel']} panel on {row['target']}")
        panel, now = look.panels.get(name), look.spots.get(name)
        floats = offered or not isinstance(placed.spot, Floating)
        spot, question = placed.spot if floats else _NOT_FLOATED, None
        pin = _pin(desk, placed, now is not None, pinned, made)
        if now is not None:
            does = Step.KEEP if same(now, spot) else Step.MOVE
        elif panel is None or panel.seen in (Seen.CLOSED, Seen.IN_DOUBT):
            does, question = _to_open(desk, name, placed.kind, pin, follows)
        else:
            raise refuse(Fault.OTHER_WINDOW, f"{name} shares another window of this session")
        if does is Step.MOVE and panel.child == look.focus:
            raise refuse(Fault.FOCUSED, f"{name} has the keyboard focus")
        if does is not Step.NOTHING_TO_SHOW:
            shown.add(name)
            if isinstance(spot, Split) and spot.beside not in (None, *shown):
                raise refuse(Fault.NEIGHBOUR, f"{name} goes beside {spot.beside}, which has nothing to show")
        steps.append(Planned(name, placed.kind, does, spot, now, question, floats, pin,
                             placed.pin if pin is Shown.SHOW else None))
        desk.scope.rex.require_methods(*_methods(steps[-1]))
    return Plan(tuple(steps), follows)


def _receipt(desk: Desk, name: LayoutName, layout: Layout, plan: Plan, look: Look, earlier: Receipt | None) -> Receipt:
    """The arrangement before the first layout is kept until it is restored; a later layout only adds to it."""
    rows = {row.name: row for row in (() if earlier is None else earlier.rows)}
    for panel, spot in look.spots.items():
        rows.setdefault(panel, Moved(panel, spot))
    for step in plan.steps:
        if step.step is not Step.OPEN or isinstance(rows.get(step.name), Moved):
            continue
        panel, claimed = look.panels.get(step.name), rex_panels.operation_of(desk.session, step.name)
        if panel is not None and panel.seen is Seen.IN_DOUBT:
            # That claim keeps its own key. Without a matching row somebody else is opening this panel.
            if step.name in rows and rows[step.name].operation != claimed:
                del rows[step.name]
            continue
        rows[step.name] = Opened(step.name, Operation(secrets.token_hex()))
    first = Receipt(name, look.focus, ()) if earlier is None else earlier
    pins = dict(first.pins) | {step.name: step.keep for step in plan.steps if step.keep is not None}
    return Receipt(name, first.focus, tuple(rows.values()),
                   layout.evidence if plan.evidence is Shown.SHOW else first.showed, tuple(pins.items()))


def _definite(error: RexActionRefused | RexLayerError) -> bool:
    if isinstance(error, RexTransportError):
        return error.code == _REFUSED_BY_REX
    return error.code not in (Fault.IN_DOUBT, "panel_in_doubt")


def _carry_out(desk: Desk, layout: Layout, plan: Plan, receipt: Receipt) -> None:
    try:
        _show(desk, layout, plan)
    except ValueError as error:
        raise refuse(Fault.EVIDENCE, "The evidence of this layout changed while it was applied", error) from error
    order = tuple(placed.name for placed in layout.panels)
    keys = {row.name: row.operation for row in receipt.rows if isinstance(row, Opened)}
    for step in plan.steps:
        if step.step is Step.NOTHING_TO_SHOW:
            continue
        if step.step is Step.OPEN:
            side = step.spot.side if isinstance(step.spot, Split) else rex_panels.default_side(desk.scope.rex)
            document = rex_panels.document_of(desk.session, step.name) if step.kind is PanelKind.SCRIPT else None
            rex_panels.open_named(desk.scope, desk.session, step.name, step.kind.value, step.question, side, document=document,
                                  program=desk.program, operation=keys.get(step.name), keep=step.keep)
        desk.put(step.name, step.spot, order)


def _show(desk: Desk, layout: Layout, plan: Plan) -> None:
    """The evidence comes first, so that no panel opens on something else."""
    if plan.evidence is Shown.SHOW:
        rex_layout_evidence.select(desk.session, layout.evidence)
    for step in plan.steps:
        if step.keep is not None and step.step in (Step.KEEP, Step.MOVE):
            rex_layout_evidence.pin(desk.session, step.name, step.keep)


def _take_back(desk: Desk, receipt: Receipt, earlier: Receipt | None = None) -> None:
    """Evidence that a layout chose goes away again, or back to what an earlier layout chose."""
    before = {} if earlier is None else dict(earlier.pins)
    for name, kept in receipt.pins:
        if before.get(name) != kept and rex_layout_evidence.release(desk.session, name, kept) and name in before:
            rex_layout_evidence.pin(desk.session, name, before[name])
    showed = None if earlier is None else earlier.showed
    if receipt.showed not in (None, showed) and rex_layout_evidence.forget(desk.session, receipt.showed) and showed:
        rex_layout_evidence.select(desk.session, showed)


def apply_layout(desk: Desk, name: LayoutName) -> dict[str, object]:
    layout = load(name)
    if not layout.enabled:
        raise refuse(Fault.OFF, f"The layout {name} is off")
    look = desk.look(tuple(placed.name for placed in layout.panels))
    earlier = read_receipt(desk.owner)
    plan = _plan(desk, layout, look, earlier)
    if plan.changes:
        receipt = _receipt(desk, name, layout, plan, look, earlier)
        write_receipt(desk.owner, receipt)
        try:
            _carry_out(desk, layout, plan, receipt)
        except (RexActionRefused, RexLayerError) as error:
            raise _stopped(desk, name, look, receipt, earlier, error) from error
    after = desk.look(tuple(placed.name for placed in layout.panels)).spots
    return {"layout": name, "changed": plan.changes, "evidence": plan.evidence.value, "panels": [
        step.to_json() | {"now": spot_json(after[step.name]) if step.name in after else None} for step in plan.steps]}


def _stopped(desk: Desk, name: LayoutName, look: Look, receipt: Receipt, earlier: Receipt | None,
             error: RexActionRefused | RexLayerError) -> RexActionRefused:
    """Undo this attempt when Rex said no. A lost answer keeps the receipt, so that a retry can settle it."""
    cause = f"{error.code}: {error}"
    if not _definite(error):
        return refuse(Fault.IN_DOUBT, f"{name} is partly applied; apply or restore it again", cause)
    before = () if earlier is None else earlier.rows
    opened = [row for row in receipt.rows if isinstance(row, Opened) and row not in before]
    try:
        desk.undo([*opened, *(Moved(panel, spot) for panel, spot in look.spots.items())])
        _take_back(desk, receipt, earlier)
    except (RexActionRefused, RexLayerError) as second:
        return refuse(Fault.IN_DOUBT, f"{name} is partly applied; restore it again", f"{cause}; then {second.code}: {second}")
    except ValueError as second:
        return refuse(Fault.IN_DOUBT, f"{name} is partly applied; restore it again", f"{cause}; then {second}")
    write_receipt(desk.owner, earlier)
    return refuse(Fault.UNDONE, f"{name} was not applied, and nothing is changed", cause)


def restore_layout(desk: Desk) -> dict[str, object]:
    """Back to the arrangement before the first layout. Safe to repeat until it finishes."""
    if (receipt := read_receipt(desk.owner)) is None:
        raise refuse(Fault.NOT_APPLIED, "No layout is applied here")
    focus = desk.look().focus
    report = desk.undo(receipt.rows)
    returned = desk.return_focus(focus, receipt.focus)
    _take_back(desk, receipt)
    write_receipt(desk.owner, None)
    return {"layout": receipt.layout, "focus_returned": returned,
            "panels": [{"panel": panel, "did": did.value} for panel, did in report]}


def _save(scope: Scope, values: Values) -> dict[str, object]:
    name = layout_name(values["name"])
    with Desk.of(scope) as desk:
        look, (_, data) = desk.look(), desk.session.snapshot()
        away = [panel.name for panel in look.panels.values()
                if panel.name not in look.spots and panel.seen in (Seen.FLOATING, Seen.MINIMIZED, Seen.SPLIT)]
        if away:
            raise refuse(Fault.OTHER_WINDOW, f"{away[0]} shares another window of this session")
        if not look.spots:
            raise refuse(Fault.NOTHING_OPEN, "No panel is open here")
        pins, follows = rex_layout_evidence.pins(desk.session), rex_layout_evidence.selected(desk.session)
        layout = Layout(tuple(Placed(panel, PanelKind(data["blocks"][panel]["panel"]), spot, pins.get(panel))
                              for panel, spot in look.spots.items()), evidence=follows)
        path = save(name, layout, overwrite=values.get("replace") is True)
    return {"layout": name, "file": str(path)} | layout.to_json()


def _preview(scope: Scope, values: Values) -> dict[str, object]:
    name = layout_name(values["name"])
    layout = load(name)
    with Desk.of(scope) as desk:
        look = desk.look(tuple(placed.name for placed in layout.panels))
        plan = _plan(desk, layout, look, read_receipt(desk.owner))
    return {"layout": name, "enabled": layout.enabled, "evidence": plan.evidence.value,
            "steps": [step.to_json() for step in plan.steps],
            "left_alone": sorted(set(look.spots) - {step.name for step in plan.steps})}


def _apply(scope: Scope, values: Values) -> dict[str, object]:
    with Desk.of(scope) as desk:
        return apply_layout(desk, layout_name(values["name"]))


def _restore(scope: Scope, values: Values) -> dict[str, object]:
    with Desk.of(scope) as desk:
        return restore_layout(desk)


def _restored(desk: Desk, name: LayoutName) -> list[dict[str, object]] | None:
    receipt = read_receipt(desk.owner)
    return restore_layout(desk)["panels"] if receipt is not None and receipt.layout == name else None


def disable_layout(desk: Desk, name: LayoutName) -> dict[str, object]:
    """Put the arrangement back first. A layout whose panels could not be put back stays on."""
    layout = load(name)
    restored = _restored(desk, name)
    save(name, replace(layout, enabled=False), overwrite=True)
    return {"layout": name, "enabled": False, "restored": restored}


def delete_layout(desk: Desk, name: LayoutName) -> dict[str, object]:
    """Put the arrangement back first, then remove the file. The panels and their evidence stay."""
    restored = _restored(desk, name)
    delete(name)
    return {"layout": name, "deleted": True, "restored": restored}


def _delete(scope: Scope, values: Values) -> dict[str, object]:
    with Desk.of(scope) as desk:
        return delete_layout(desk, layout_name(values["name"]))


def _disable(scope: Scope, values: Values) -> dict[str, object]:
    with Desk.of(scope) as desk:
        return disable_layout(desk, layout_name(values["name"]))


def _enable(scope: Scope, values: Values) -> dict[str, object]:
    name = layout_name(values["name"])
    save(name, replace(load(name), enabled=True), overwrite=True)
    return {"layout": name, "enabled": True}


def _keys() -> dict[str, list[str]]:
    """The keys that this person's action file gives to each layout."""
    found: dict[str, list[str]] = {}
    for binding in load_user().keys:
        if binding.action == "synth_code_layout_apply" and "name" in dict(binding.args):
            found.setdefault(str(dict(binding.args)["name"]), []).append(binding.key)
    return found


def _row(name: LayoutName, store: Path | None) -> dict[str, object]:
    """A damaged file is listed with its own refusal, so that it does not hide the others."""
    try:
        layout = load(name, store)
    except RexActionRefused as error:
        return {"name": name, "refused": error.payload()}
    return {"name": name, "enabled": layout.enabled, "panels": [placed.name for placed in layout.panels]}


def saved(store: Path | None = None) -> dict[str, object]:
    """The saved layouts of this person's folder, or of another one. Rex is not asked."""
    rows = [_row(name, store) for name in names(store)]
    body = {"schema": "synth-code.rex-layouts.v1", "store_path": str(folder() if store is None else store),
            "count": len(rows), "recipes": rows}
    if store is not None:
        return body
    try:
        keys = _keys()
    except RexActionRefused as error:
        return body | {"keys_refused": error.payload()}
    return body | {"recipes": [row | {"keys": keys.get(str(row["name"]), [])} for row in rows]}


def _list(scope: Scope, values: Values) -> dict[str, object]:
    with Desk.of(scope) as desk:
        receipt = read_receipt(desk.owner)
    return saved() | {"applied": None if receipt is None else receipt.layout}


def layout_items() -> tuple[Item, ...]:
    return tuple(Item(name, name) for name in names())


HANDLERS: Mapping[str, Callable[[Scope, Values], dict[str, object]]] = {
    "synth_code_layout_list": _list, "synth_code_layout_save": _save, "synth_code_layout_preview": _preview,
    "synth_code_layout_apply": _apply, "synth_code_layout_restore": _restore, "synth_code_layout_disable": _disable,
    "synth_code_layout_enable": _enable, "synth_code_layout_delete": _delete,
}
