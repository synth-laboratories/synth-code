"""The order of the slash menu and of `/help`: what fits now, what was used last, then by group.

Typing narrows by name first, then by the other names, then by words of the description.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Final

from .cells import cell_width, clip_words
from .commands import CommandSpec
from .limits import LIMITS

__all__ = ["IN_THE_APP", "ONLY_IN_THE_APP", "PLACES", "AppCommand", "Group", "Menu", "Moment", "Place", "grouped_help", "menu_rows", "offer", "worded"]

Choice = tuple[str, CommandSpec]


class Group(StrEnum):
    SESSION = "Session"
    AGENTS = "Agents"
    MODEL = "Model and access"
    WORK = "Files and results"
    RESEARCH = "Research"
    SETUP = "Setup"


class Moment(StrEnum):
    """What the session is in the middle of; each one brings its own commands to the top."""

    APPROVAL = "approval"
    WORKING = "working"
    FAILED = "failed"
    QUEUED = "queued"
    PAUSED = "paused"
    SUBAGENTS = "subagents"
    EMPTY = "empty"


_FITS: Mapping[Moment, tuple[str, ...]] = {
    Moment.APPROVAL: ("approvals", "diff"),
    Moment.FAILED: ("failed",),
    Moment.WORKING: ("steer", "cancel"),
    Moment.PAUSED: ("resume",),
    Moment.QUEUED: ("withdraw",),
    Moment.SUBAGENTS: ("subagents",),
    Moment.EMPTY: ("resume", "model"),
}

# A command that does something else at such a moment.
_DOES_THEN: Mapping[Moment, Mapping[str, str]] = {Moment.PAUSED: {"resume": "Go on after the pause"}}


def worded(spec: CommandSpec, moments: Iterable[Moment]) -> CommandSpec:
    """SPEC with the words for what it does now."""
    does = next((words for moment in moments if (words := _DOES_THEN.get(moment, {}).get(spec.name))), None)
    return spec if does is None else replace(spec, help=does)


@dataclass(frozen=True, slots=True)
class Place:
    group: Group
    # A rare command is found by typing and in `/help`; the open menu leaves it out.
    rare: bool = False


def _places(group: Group, listed: str, rare: str = "") -> dict[str, Place]:
    return {name: Place(group) for name in listed.split()} | {name: Place(group, True) for name in rare.split()}


# The order here is the order on screen.
PLACES: Mapping[str, Place] = {
    **_places(Group.SESSION, "status goal plan context usage new resume fork compact memory thread help exit",
              "back trace steer cancel failed rerun withdraw checkpoint version"),
    **_places(Group.AGENTS, "subagents sideagents manager", "agents ask angel sidebar"),
    **_places(Group.MODEL, "model permissions approvals login", "approve deny later yolo auto-allow throttle folder off-limits model-access security auto-approve box leak sites service-tier providers keys settings-apply profile"),
    **_places(Group.WORK, "diff notebook panels blocks", "edit create review command-log layout portals results views pin publish note event cause grade constraint panel"),
    **_places(Group.RESEARCH, "research index", "graph forge rhodes experimental explain recommend preference choose study trial workflow save-workflow"),
    **_places(Group.SETUP, "plugins skills mcp notify feedback", "events composition"),
}


class AppCommand(StrEnum):
    """What the Mac app does for a command. Its `ComposerCommand` has the same values."""

    NEW = "new"
    SESSIONS = "sessions"
    MANAGER = "manager"
    STOP = "stop"
    RERUN = "rerun"
    USAGE = "usage"
    MODEL = "model"
    PERMISSIONS = "permissions"
    PLUGINS = "plugins"
    PORTALS = "portals"
    SUBAGENTS = "subagents"
    SIDE_AGENTS = "side_agents"
    EFFORT = "effort"
    FOLDER = "folder"
    OFF_LIMITS = "off_limits"
    MODEL_ACCESS = "model_access"
    SECURITY = "security"
    BOX = "box"
    LEAK = "leak"
    AUTO_APPROVE = "auto_approve"
    SITES = "sites"
    COPY = "copy"
    INSPECTOR = "inspector"
    GOAL = "goal"
    PLAN = "plan"
    COMPACT = "compact"
    STEER = "steer"
    MANUAL = "manual"
    YOLO = "yolo"
    LOGIN = "login"
    TERMINAL = "terminal"
    STATUS = "status"


# The commands that the message box of the app offers.
IN_THE_APP: Mapping[str, AppCommand] = {
    "goal": AppCommand.GOAL, "plan": AppCommand.PLAN,
    "new": AppCommand.NEW, "resume": AppCommand.SESSIONS, "manager": AppCommand.MANAGER, "cancel": AppCommand.STOP,
    "rerun": AppCommand.RERUN, "usage": AppCommand.USAGE, "model": AppCommand.MODEL,
    "permissions": AppCommand.PERMISSIONS, "plugins": AppCommand.PLUGINS, "portals": AppCommand.PORTALS,
    "subagents": AppCommand.SUBAGENTS, "sideagents": AppCommand.SIDE_AGENTS,
    "folder": AppCommand.FOLDER, "off-limits": AppCommand.OFF_LIMITS, "model-access": AppCommand.MODEL_ACCESS, "security": AppCommand.SECURITY, "box": AppCommand.BOX, "leak": AppCommand.LEAK, "auto-approve": AppCommand.AUTO_APPROVE, "sites": AppCommand.SITES, "compact": AppCommand.COMPACT, "steer": AppCommand.STEER, "yolo": AppCommand.YOLO,
    "login": AppCommand.LOGIN, "status": AppCommand.STATUS,
}
# What only the app has: there is no such command in the terminal, or it stands under another one.
ONLY_IN_THE_APP: Mapping[str, tuple[AppCommand, str]] = {
    "effort": (AppCommand.EFFORT, "How long Core thinks"),
    "manual": (AppCommand.MANUAL, "Ask before each change again"),
    "copy": (AppCommand.COPY, "Copy the conversation, its folder or its ID"),
    "inspector": (AppCommand.INSPECTOR, "Workflow and papers"),
    "terminal": (AppCommand.TERMINAL, "The terminal of this session"),
}


@dataclass(frozen=True, slots=True)
class Menu:
    """The offered spellings in order, and the heading that stands above some of them."""

    choices: tuple[Choice, ...] = ()
    headings: Mapping[int, str] = field(default_factory=dict)


def _by_place(specs: Iterable[CommandSpec]) -> list[CommandSpec]:
    order = {name: at for at, name in enumerate(PLACES)}
    return sorted(specs, key=lambda spec: order[spec.name])


def _open(specs: Sequence[CommandSpec], moments: Iterable[Moment], recent: Iterable[str]) -> Menu:
    known = {spec.name: spec for spec in specs}
    sections: list[tuple[str, list[str]]] = [
        ("Now", [name for moment in _FITS if moment in set(moments) for name in _FITS[moment]]),
        ("Recent", list(recent)),
    ]
    listed = _by_place(spec for spec in specs if not PLACES[spec.name].rare)
    sections += [(group.value, [spec.name for spec in listed if PLACES[spec.name].group is group]) for group in Group]
    choices: list[Choice] = []
    headings: dict[int, str] = {}
    seen: set[str] = set()
    for heading, names in sections:
        fresh = [name for name in dict.fromkeys(names) if name in known and name not in seen]
        if heading == "Recent":
            fresh = fresh[: LIMITS.completion_recent_max]
        if fresh:
            headings[len(choices)] = heading
            choices += [("/" + name, known[name]) for name in fresh]
            seen.update(fresh)
    return Menu(tuple(choices), headings)


def _rank(spec: CommandSpec, typed: str) -> tuple[int, str] | None:
    """How well SPEC matches, and the spelling that matched."""
    if typed in spec.spellings:
        return 0, typed
    if spec.name.startswith(typed):
        return (2 if PLACES[spec.name].rare else 1), spec.name
    for alias in spec.aliases:
        if alias.startswith(typed):
            return 3, alias
    words = spec.help.lower().replace("-", " ").replace(",", " ").split()
    if len(typed) >= LIMITS.command_word_search_min_chars and any(word.startswith(typed) for word in words):
        return 4, spec.name
    return None


def offer(draft: str, specs: Sequence[CommandSpec], *, moments: Iterable[Moment] = (), recent: Iterable[str] = ()) -> Menu:
    """The commands to offer for DRAFT. SPECS are the ones this edition and run have."""
    if not draft.startswith("/") or any(ch.isspace() for ch in draft):
        return Menu()
    typed = draft[1:].lower()
    if not typed:
        return _open(specs, moments, recent)
    found = [(rank, spec) for spec in _by_place(specs) if (rank := _rank(spec, typed)) is not None]
    found.sort(key=lambda match: match[0][0])
    return Menu(tuple(("/" + spelling, spec) for (_, spelling), spec in found))


def menu_rows(menu: Menu, index: int, room: int, width: int, title: str = "Commands") -> list[tuple[str, str]]:
    """The menu in at most ROOM rows, with the selected choice in view."""
    rows: list[tuple[str, str]] = []
    selected = 0
    for at, (name, spec) in enumerate(menu.choices):
        if at in menu.headings:
            rows.append(("muted", f"  {menu.headings[at]}"))
        active = at == index
        if active:
            selected = len(rows)
        lead = f"{'›' if active else ' '} {name:<16} "
        text = lead + clip_words(spec.help, max(0, width - cell_width(lead)))
        rows.append(("selection" if active else "", text.rstrip()))
    # A short terminal keeps a third of its rows for the conversation.
    height = min(room - 1, max(room * 2 // 3, 1), LIMITS.completion_menu_rows_max)
    start = max(0, min(selected - height + 1, len(rows) - height))
    if index == 0:
        start = 0
    return [("brand", f"{title}  {index + 1}/{len(menu.choices)}"), *rows[start : start + height]]


_HELP_CELLS: Final = 74
"""An 80 cell terminal less the margins of an overlay."""


def _help_row(row: str) -> str:
    """The usage and what it does on one line, or the second under the first."""
    usage, gap, does = row.partition("  ")
    return f"  {usage}\n      {does}" if gap and len(row) + 2 > _HELP_CELLS else f"  {row}"


def grouped_help(rows: Mapping[str, str]) -> str:
    """`/help`: every command of this edition under its group, the rare ones after the common ones."""
    lines: list[str] = []
    for group in Group:
        names = [name for name, place in PLACES.items() if place.group is group and name in rows]
        if names:
            lines += ([""] if lines else []) + [group.value, *(_help_row(rows[name]) for name in names)]
    return "\n".join(lines)
