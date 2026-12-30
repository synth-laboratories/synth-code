"""Optional terminal presentation of routine activity beneath an explicit tool anchor."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .cells import cell_width
from .limits import LIMITS
from .render_types import Row
from .transcript_frames import ToolKind
from .turn_speed import TurnSpeeds
from .view import fit_cells

AUTO_GROUP_PREFIX = "auto:"
TURN_CALLS_PREFIX = "calls:"

__all__ = [
    "AUTO_GROUP_PREFIX",
    "TURN_CALLS_PREFIX",
    "ActivityGroup",
    "AutoEffectRows",
    "ToolAnchor",
    "ToolRows",
    "TurnReply",
    "group_activity",
    "group_members",
]


@dataclass(frozen=True, slots=True)
class ToolAnchor:
    run: str
    turn: str
    tool_id: str


@dataclass(frozen=True, slots=True)
class TurnReply:
    """Where a Core turn's first reply row sits, for a turn whose calls painted no tool row."""

    turn: str
    start: int


@dataclass(frozen=True, slots=True)
class ActivityGroup:
    group_id: str
    expanded: bool
    anchor: ToolAnchor | None = None
    include_descendants: bool = False
    selected: tuple[ToolAnchor, ...] = ()

    @classmethod
    def decode(cls, data: Mapping[str, object]) -> ActivityGroup:
        group_id, run, turn = (_identity(data[field]) for field in ("group_id", "run", "turn"))
        expanded = data["expanded"]
        if type(expanded) is not bool:
            raise TypeError("Invalid activity group expansion flag")
        selection = data.get("tool_ids", [])
        if not isinstance(selection, list):
            raise TypeError("Invalid activity group tool selection")
        if selection:
            cap = LIMITS.activity_group_tools_max
            if not 2 <= len(selection) <= cap or "tool_id" in data or "include_descendants" in data:
                raise ValueError(f"Explicit activity group requires 2–{cap} selected tools")
            tools = tuple(_identity(tool) for tool in selection)
            if len(tools) != len(set(tools)):
                raise ValueError("Activity group tool selection must be unique")
            return cls(
                group_id, expanded, selected=tuple(ToolAnchor(run, turn, tool) for tool in tools)
            )
        descendants = data["include_descendants"]
        if type(descendants) is not bool:
            raise TypeError("Invalid activity group descendants flag")
        return cls(
            group_id, expanded, ToolAnchor(run, turn, _identity(data["tool_id"])), descendants
        )


def _identity(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("Invalid activity group identifier")
    if not value or len(value) > 128:
        raise ValueError("Invalid activity group identifier length")
    return value


@dataclass(frozen=True, slots=True)
class AutoEffectRows:
    """Row span of one settled auto-approved effect that can fold into a tool burst."""

    turn: str | None
    start: int
    stop: int


@dataclass(frozen=True, slots=True)
class ToolRows:
    anchor: ToolAnchor
    parent: ToolAnchor | None
    kind: ToolKind
    handled: bool
    start: int
    stop: int
    settled: bool = False
    target: str = ""

    @property
    def routine(self) -> bool:
        return self.handled and self.kind in {
            ToolKind.COMMAND,
            ToolKind.READ,
            ToolKind.SEARCH,
            ToolKind.LIST,
        }


def group_members(tools: Sequence[ToolRows], groups: Sequence[ActivityGroup]):
    """Resolve the group members and their insertion points for rendering and follow."""
    by_anchor = {tool.anchor: tool for tool in tools}
    scopes = {}
    for group in groups:
        if group.anchor in by_anchor:
            scopes.setdefault(group.anchor, group)

    claimed = set(scopes)
    entries_by_group = []
    for group in groups:
        if not group.selected:
            continue
        selected = []
        for anchor in group.selected:
            tool = by_anchor.get(anchor)
            if tool is not None and tool.routine and anchor not in claimed:
                claimed.add(anchor)
                selected.append(tool)
        if selected:
            first = min(tool.start for tool in selected)
            entries_by_group.append((group, first, True, selected))

    members = {anchor: [] for anchor in scopes}
    for tool in tools:
        if not tool.routine or tool.anchor in claimed:
            continue
        owner = _owner(tool, by_anchor, scopes)
        if owner is not None:
            members[owner].append(tool)
    for anchor, entries in members.items():
        if entries:
            entries_by_group.append((scopes[anchor], by_anchor[anchor].stop - 1, False, entries))

    return entries_by_group


def _row_text(row: Row) -> str:
    content = row[1]
    return content if isinstance(content, str) else "".join(segment.text for segment in content)


def _fit_label(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if cell_width(text) <= width:
        return text
    return fit_cells(text, width - 1) + "…"


def _activity_label(entries: Sequence[ToolRows], rows, expanded: bool) -> str:
    glyph = "▾" if expanded else "▸"
    kinds = {
        ToolKind.COMMAND if tool.target == "command_result" else tool.kind
        for tool in entries
    }
    descriptions = {
        ToolKind.READ: "read files",
        ToolKind.SEARCH: "searched",
        ToolKind.LIST: "listed files",
        ToolKind.COMMAND: "ran commands",
    }
    if kinds == {ToolKind.READ} and any(tool.target != "read_file" for tool in entries):
        kinds = {ToolKind.UNKNOWN}
    if kinds <= descriptions.keys():
        phrases = [text for kind, text in descriptions.items() if kind in kinds]
        return f"{glyph} {', '.join(phrases).capitalize()} · {len(entries)} calls"
    latest = _row_text(rows[entries[-1].start]).removeprefix("• ").strip()
    suffix = f" · {latest}" if latest else ""
    return f"{glyph} {len(entries)} tool calls{suffix}"


def _bridgeable_gap(
    rows,
    start: int,
    stop: int,
    turn: str,
    auto_effects: Sequence[AutoEffectRows],
) -> bool:
    """True when `start..stop` is empty or contains only blanks and auto-completed effects."""
    if start == stop:
        return True
    if start < stop and all(rows[i][0] == "blank" for i in range(start, stop)):
        return True
    if start > stop or not auto_effects:
        return False
    covered = {
        row_index
        for effect in auto_effects
        if effect.turn in (None, turn) and start <= effect.start < effect.stop <= stop
        for row_index in range(effect.start, effect.stop)
    }
    return bool(covered) and all(
        rows[row_index][0] == "blank" or row_index in covered for row_index in range(start, stop)
    )


def _trailing_auto_effects_stop(
    rows,
    stop: int,
    turn: str,
    auto_effects: Sequence[AutoEffectRows],
) -> int:
    """Extend a collapsed tool burst past consecutive trailing auto-completed effects."""
    end = stop
    for effect in auto_effects:
        if effect.start < end:
            continue
        if effect.turn not in (None, turn):
            break
        if all(rows[row_index][0] == "blank" for row_index in range(end, effect.start)):
            end = effect.stop
        else:
            break
    return end


def _receipts_between_calls(
    rows,
    tools: Sequence[ToolRows],
    auto_effects: Sequence[AutoEffectRows],
    *, folds: frozenset[str], expanded: frozenset[str], unfolded: str | None,
) -> list[tuple[int, int]]:
    """The receipts of finished effects that stand under calls of one turn, with the blank rows around them.

    Calls stand close together, whether an effect came between them or not. While a turn works its receipts
    are hidden between any two calls. Once it FOLDS, a call that stays on screen says itself how it ended;
    EXPANDED turns show every receipt; the UNFOLDED one shows its calls only.
    """
    spans = []
    ordered = sorted(tools, key=lambda item: item.start)
    for index, call in enumerate(ordered):
        after = ordered[index + 1] if index + 1 < len(ordered) else None
        turn = call.anchor.turn
        if turn in expanded:
            continue
        if turn == unfolded and (after is None or after.anchor.turn != turn):
            spans.append((call.stop, _trailing_auto_effects_stop(rows, call.stop, turn, auto_effects)))
        elif turn in folds and turn != unfolded:
            if not call.settled:
                end = _trailing_auto_effects_stop(rows, call.stop, turn, auto_effects)
                spans.append((call.stop, end))
        elif (
            after is not None and (after.anchor.run, after.anchor.turn) == (call.anchor.run, turn)
            and _bridgeable_gap(rows, call.stop, after.start, turn, auto_effects)
        ):
            spans.append((call.stop, after.start))
    return [span for span in spans if span[0] < span[1]]


def _with_gap(rows, start: int, summary: int) -> int:
    """Where a folded run begins. The blank row above it goes too, unless the turn's summary stands below it."""
    return start - 1 if start > summary and rows[start - 1][0] == "blank" else start


def _auto_tool_runs(
    rows,
    tools: Sequence[ToolRows],
    claimed: set[ToolAnchor],
    auto_effects: Sequence[AutoEffectRows] = (),
) -> list[list[ToolRows]]:
    """Maximal consecutive runs of settled, unclaimed tool calls within one turn."""
    runs: list[list[ToolRows]] = []
    current: list[ToolRows] = []
    for tool in sorted(tools, key=lambda item: item.start):
        if not tool.settled or tool.anchor in claimed:
            if current:
                runs.append(current)
            current = []
            continue
        if (
            current
            and (tool.anchor.run, tool.anchor.turn) == (current[-1].anchor.run, current[-1].anchor.turn)
            and _bridgeable_gap(rows, current[-1].stop, tool.start, tool.anchor.turn, auto_effects)
        ):
            current.append(tool)
        else:
            if current:
                runs.append(current)
            current = [tool]
    if current:
        runs.append(current)
    return runs


def group_activity(
    rows,
    tools: Sequence[ToolRows],
    groups: Sequence[ActivityGroup],
    width: int,
    *,
    consolidate_tools: bool = False,
    expanded_auto_groups: frozenset[str] = frozenset(), work_times=None, replying=frozenset(),
    auto_effects: Sequence[AutoEffectRows] = (), turn_calls=None, replies: Sequence[TurnReply] = (),
    unfolded: str | None = None, speeds: TurnSpeeds | None = None,
):
    """Plan the sparse row edits for explicit activity groups and consolidated tool runs.

    `turn_calls` (`turn -> calls made`) counts every call a turn asked for, including those
    with no tool row; a turn's latest run shows that count, never just the rows since the last
    job or message row (08B showed 6 of 11, 04B 1 of 4).

    A turn gets one summary: its earlier runs fold under the latest one (08B showed `2 tool
    calls` beside `11 tool calls`). A settled turn whose calls painted no tool row (`ui`,
    `monitor_list`) still gets its count above its reply (04B turn 1 showed none).

    The rule for what survives the fold, stated once: a fold hides only a turn's settled, successful
    tool rows (and the auto-approved receipts beside them). Every other row of the turn (a failed
    call, a `Workflow · east ✗` result, a Manager note, a cited file) stays painted, below the turn's
    summary, which sits where the turn's work began (qra35: placed at the latest run, it pushed the
    failure above it and off the final screen).

    The turn `unfolded` stands open until the owner closes it: its calls are all that it left behind.
    """
    entries_by_group = group_members(tools, groups)
    hidden = []
    summaries = {}
    claimed: set[ToolAnchor] = set()
    unrowed: list[tuple[int, str, str]] = []
    for group, position, before, entries in entries_by_group:
        if group.anchor is not None:
            claimed.add(group.anchor)
        claimed.update(tool.anchor for tool in entries)
        count = len(entries)
        noun = "tool" if count == 1 else "tools"
        label = f"  {count} completed {noun} · {'expanded' if group.expanded else 'collapsed'}"
        summaries[position, before] = group.group_id, fit_cells(label, width)
        if not group.expanded:
            for tool in entries:
                start = tool.start
                if start > 0 and rows[start - 1][0] == "blank":
                    start -= 1
                hidden.append((start, tool.stop))

    if consolidate_tools:
        ordered_effects = tuple(sorted(auto_effects, key=lambda item: item.start))
        auto_runs = _auto_tool_runs(rows, tools, claimed, ordered_effects)
        latest = {run[0].anchor.turn: index for index, run in enumerate(auto_runs)}
        latest_ids = {
            turn: f"{AUTO_GROUP_PREFIX}{turn}:{auto_runs[index][0].anchor.tool_id}"
            for turn, index in latest.items()
        }
        # The owner's key turns a group round: it closes the one that stands open.
        open_groups = expanded_auto_groups ^ {latest_ids[turn] for turn in latest if turn == unfolded}
        # Where a turn's work began: its one summary sits there, so every row the fold leaves
        # visible (a failed workflow branch, a Manager note, a cited file) reads under it (qra35).
        began: dict[str, int] = {}
        for index, entries in enumerate(auto_runs):
            first = entries[0]
            group_id = f"{AUTO_GROUP_PREFIX}{first.anchor.turn}:{first.anchor.tool_id}"
            expanded = group_id in open_groups
            if (
                work_times is not None
                and latest[first.anchor.turn] != index
                and (
                    (first.anchor.turn, first.anchor.tool_id) in work_times
                    or first.anchor.turn in replying
                )
            ):
                # An earlier run of a turn folds under the turn's one summary.
                began.setdefault(first.anchor.turn, first.start)
                if latest_ids[first.anchor.turn] not in open_groups:
                    end = _trailing_auto_effects_stop(
                        rows, entries[-1].stop, entries[-1].anchor.turn, ordered_effects
                    )
                    hidden.append((_with_gap(rows, first.start, began[first.anchor.turn]), end))
                continue
            key = first.anchor.turn, first.anchor.tool_id
            if work_times is None:
                if len(entries) == 1:
                    continue
                label = _activity_label(entries, rows, expanded)
            elif key not in work_times and first.anchor.turn not in replying:
                # While tools run, hide successful receipts only. Errors stay visible.
                end = _trailing_auto_effects_stop(rows, entries[-1].stop, first.anchor.turn, ordered_effects)
                for effect in ordered_effects:
                    if first.start <= effect.start < end and effect.turn in (None, first.anchor.turn):
                        start = effect.start
                        if start > first.start and rows[start - 1][0] == "blank":
                            start -= 1
                        hidden.append((start, effect.stop))
                continue
            else:
                seconds = work_times.get(key)
                count = len(entries)
                if turn_calls and latest.get(first.anchor.turn) == index:
                    count = max(count, turn_calls.get(first.anchor.turn, 0))
                text = f"{count} tool call" + ("s" if count != 1 else "")
                if seconds:
                    # One row keeps both when the turn ends (05B: `3 tool calls` became `Worked for 9s`).
                    # A time below one second says nothing.
                    duration = f"{seconds // 60}m" if seconds >= 60 else f"{seconds}s"
                    text = f"Worked for {duration} · {text}"
                if expanded and speeds is not None and (speed := speeds.line(first.anchor.turn)):
                    text += f" · {speed}"
                label = text + (" ▾" if expanded else " ›")
            summary = began.get(first.anchor.turn, first.start)
            summaries[summary, True] = group_id, _fit_label(label, width)
            if not expanded:
                end = _trailing_auto_effects_stop(
                    rows, entries[-1].stop, entries[-1].anchor.turn, ordered_effects
                )
                hidden.append((_with_gap(rows, first.start, summary), end))

        if work_times is not None:
            answered = {turn for turn, _ in work_times} | replying
            folds = frozenset(
                turn for turn, index in latest.items()
                if turn in replying or (turn, auto_runs[index][0].anchor.tool_id) in work_times)
            # A turn without a summary has nothing to open, so its receipts stay.
            shown = {turn for turn in folds if latest_ids[turn] in open_groups and turn != unfolded} | (answered - latest.keys())
            hidden += _receipts_between_calls(rows, tools, ordered_effects, folds=folds, expanded=frozenset(shown), unfolded=unfolded)
        rowed = {tool.anchor.turn for tool in tools}
        for reply in replies:
            count = (turn_calls or {}).get(reply.turn, 0)
            if work_times is None or not count or reply.turn in rowed or reply.turn in replying:
                continue
            text = f"{count} tool call" + ("s" if count != 1 else "")
            unrowed.append((reply.start, f"{TURN_CALLS_PREFIX}{reply.turn}", _fit_label(text, width)))

    insertions = [
        (position if before else position + 1, group_id, Row("muted", text))
        for (position, before), (group_id, text) in sorted(summaries.items())
    ]
    # Above the reply, set apart from it like a run's summary: `2 tool calls`, a blank, the reply.
    for start, key, text in unrowed:
        insertions += [(start, key, Row("muted", text)), (start, f"{key}:gap", Row("blank", ""))]
    insertions.sort(key=lambda item: item[0])
    return hidden, insertions


def _owner(tool: ToolRows, by_anchor, scopes) -> ToolAnchor | None:
    parent = tool.parent
    # Tool edges are explicit. The number of tool blocks bounds even corrupt cycles.
    for depth in range(len(by_anchor)):
        if parent is None or parent.run != tool.anchor.run:
            return None
        if (group := scopes.get(parent)) is not None and (depth == 0 or group.include_descendants):
            return parent
        ancestor = by_anchor.get(parent)
        if ancestor is None or ancestor.anchor == tool.anchor:
            return None
        parent = ancestor.parent
    return None
