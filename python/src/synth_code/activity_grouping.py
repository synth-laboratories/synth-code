"""Optional terminal presentation of routine activity beneath an explicit tool anchor."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .render_types import Row
from .transcript_frames import ToolKind
from .view import fit_cells

__all__ = ["ActivityGroup", "ToolAnchor", "ToolRows", "group_activity", "group_members"]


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
            if not 2 <= len(selection) <= 32 or "tool_id" in data or "include_descendants" in data:
                raise ValueError("Explicit activity group requires 2–32 selected tools")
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
class ToolRows:
    anchor: ToolAnchor
    parent: ToolAnchor | None
    kind: ToolKind
    handled: bool
    start: int
    stop: int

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


def group_activity(rows, tools: Sequence[ToolRows], groups: Sequence[ActivityGroup], width: int):
    """Plan the sparse row edits for the tools reachable from the active groups."""
    entries_by_group = group_members(tools, groups)
    hidden = []
    summaries = {}
    for group, position, before, entries in entries_by_group:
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
