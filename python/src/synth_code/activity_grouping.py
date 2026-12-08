"""Optional terminal presentation of routine activity beneath an explicit tool anchor."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .cells import cell_width
from .limits import LIMITS
from .render_types import Row
from .transcript_frames import ToolKind
from .view import fit_cells

AUTO_GROUP_PREFIX = "auto:"

__all__ = [
    "AUTO_GROUP_PREFIX",
    "ActivityGroup",
    "AutoEffectRows",
    "ToolAnchor",
    "ToolRows",
    "group_activity",
    "group_members",
]


@dataclass(frozen=True, slots=True)
class ToolAnchor:
    run: str
    turn: str
    tool_id: str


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
            if len(current) > 1:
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
            if len(current) > 1:
                runs.append(current)
            current = [tool]
    if len(current) > 1:
        runs.append(current)
    return runs


def group_activity(
    rows,
    tools: Sequence[ToolRows],
    groups: Sequence[ActivityGroup],
    width: int,
    *,
    consolidate_tools: bool = False,
    expanded_auto_groups: frozenset[str] = frozenset(),
    auto_effects: Sequence[AutoEffectRows] = (),
):
    """Plan the sparse row edits for explicit activity groups and consolidated tool runs."""
    entries_by_group = group_members(tools, groups)
    hidden = []
    summaries = {}
    claimed: set[ToolAnchor] = set()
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
        for entries in _auto_tool_runs(rows, tools, claimed, ordered_effects):
            first = entries[0]
            group_id = f"{AUTO_GROUP_PREFIX}{first.anchor.turn}:{first.anchor.tool_id}"
            expanded = group_id in expanded_auto_groups
            latest = _row_text(rows[entries[-1].start]).removeprefix("• ").strip()
            glyph = "▾" if expanded else "▸"
            label = f"{glyph} {len(entries)} tool calls · {latest}" if latest else f"{glyph} {len(entries)} tool calls"
            summaries[first.start, True] = group_id, _fit_label(label, width)
            if not expanded:
                end = _trailing_auto_effects_stop(
                    rows, entries[-1].stop, entries[-1].anchor.turn, ordered_effects
                )
                hidden.append((first.start, end))

    insertions = [
        (position if before else position + 1, group_id, Row("muted", text))
        for (position, before), (group_id, text) in sorted(summaries.items())
    ]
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
