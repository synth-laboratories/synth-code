"""What a person decided about a project: its label, the companies that may not get it, and how far its commands reach
(SUB-1520, SUB-1533).

Actor: any agent, by its model requests. Operation: send the project's text to a company. Resource: the text of one
project, with everything derived from it: a summary, a compacted history and a message between its agents leave in
requests of the same project, so they have the same rule. One file or folder can have a stricter label than its project.
Authority: the person. `model_access` enforces the label
and the companies. The network and the folders outside hold in the command sandbox (`script_sandbox`), at the start of
a script, and in the runtime, which reads the same list (`src/project_rules.rs`).

Each setting is kept as its own value, never as the name of a preset: a later version of a preset changes no project.
A row from before a setting existed has the meaning it had then, which is the loosest value.

An agent that works in a folder also reads the folders in it. So a folder follows its own rule, those around it and
those inside it, and the strictest wins. A list that cannot be read lets nothing out.

It does not cover text that a person copies to another project, or memory that one project shares with another.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import IntEnum, auto
from pathlib import Path
from typing import Final

from .command_network import Reach
from .off_limits import folded, own_folders
from .plain_file import canonical, decode, read

__all__ = ("CLOSED", "LIST", "Label", "Network", "ProjectRules", "Rule", "RulesUnreadable", "closed_files", "keep", "rules_of",
           "stricter_projects")

LIST: Final = "project-rules.json"
_SCHEMA: Final = "synth-project-rules/v1"
_FIELDS: Final = frozenset({"project", "label", "stopped", "since"})
_LATER: Final = frozenset({"network", "project_only", "files"})


class Label(IntEnum):
    """Who may get a project's text; more is stricter."""

    PUBLIC = auto()
    PRIVATE = auto()
    NO_TRAINING = auto()
    SECRET = auto()

    @property
    def of_project(self) -> str:
        """What a project with this label is called."""
        return "Local only" if self is Label.SECRET else self.name.replace("_", " ").capitalize()


CLOSED: Final = Label.NO_TRAINING  # a file from this label on goes to no model that is not on this Mac


class Network(IntEnum):
    """What commands and scripts may reach; more is stricter."""

    ANY = auto()  # no rule: any site, after a card that a mode or a standing approval can answer
    LISTED = auto()  # listed sites; the whole network with the person's own card
    ASK = auto()  # the person's own card each time
    NONE = auto()

    @property
    def word(self) -> str:
        """As the list keeps it."""
        return self.name.lower()

    @property
    def reach(self) -> Reach | None:
        """What the launcher holds a command to (`command_network.refusal`); None without a rule."""
        return None if self is Network.ANY else Reach(self.word)


class RulesUnreadable(ValueError):
    """The list says nothing, so nothing may leave."""


@dataclass(frozen=True, slots=True)
class Rule:
    """What the person set for exactly the folder PROJECT."""

    project: Path
    label: Label = Label.PRIVATE
    stopped: frozenset[str] = frozenset()  # company ids
    network: Network = Network.ANY
    project_only: bool = False  # everything outside the project is off limits
    files: frozenset[tuple[Path, Label]] = frozenset()  # files and folders with their own label, by real path

    def label_of(self, path: Path) -> Label:
        """The label given to exactly PATH; one without its own has the loosest."""
        return max((label for file, label in self.files if folded(file) == folded(path)), default=Label.PUBLIC)

    def looser_than(self, other: Rule) -> bool:
        """Whether anything that OTHER keeps closed is open here."""
        return (self.label < other.label or not self.stopped >= other.stopped or self.network < other.network
                or self.project_only < other.project_only
                or any(self.label_of(path) < label for path, label in other.files))


@dataclass(frozen=True, slots=True)
class ProjectRules:
    """The rule of a folder, and the rules of other folders that reach it."""

    own: Rule
    others: tuple[Rule, ...] = ()
    read: Label = Label.PUBLIC  # the strictest file that the text comes from (`with_text_of`)

    @property
    def all(self) -> tuple[Rule, ...]:
        return (self.own, *self.others)

    def with_text_of(self, read: Label | None) -> ProjectRules:
        """These rules for text of files up to the label READ. None: not known, so any file here that a program can open."""
        if read is None:
            here = Path(folded(self.own.project))
            read = max((label for rule in self.all for file, label in rule.files
                        if label < CLOSED and Path(folded(file)).is_relative_to(here)), default=Label.PUBLIC)
        return replace(self, read=read)

    @property
    def label(self) -> Label:
        return max(self.read, *(rule.label for rule in self.all))

    @property
    def stopped(self) -> frozenset[str]:
        return frozenset().union(*(rule.stopped for rule in self.all))

    @property
    def network(self) -> Network:
        return max(rule.network for rule in self.all)

    @property
    def project_only(self) -> bool:
        return any(rule.project_only for rule in self.all)


def _rows(path: Path) -> list[dict]:
    try:
        raw = read(path)
        if raw is None:
            return []
        document = decode(raw)
        rows = document["projects"]
        if document["schema"] != _SCHEMA or set(document) != {"schema", "projects"}:
            raise ValueError("fields")
        for row in rows:
            texts = (row["project"], row["since"], *row["stopped"])
            if not _FIELDS <= set(row) <= _FIELDS | _LATER or not isinstance(row["stopped"], list) or not all(isinstance(text, str) for text in texts):
                raise ValueError("row")
            _rule(row)
    except NotADirectoryError:
        return []
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise RulesUnreadable(f"The rules of your projects cannot be read, so nothing is sent · {path}") from error
    return rows


def _rule(row: Mapping[str, object]) -> Rule:
    """The rule in ROW. Raises ValueError, KeyError or AttributeError when it is not one."""
    alone = row.get("project_only", False)
    if type(alone) is not bool:
        raise ValueError("project_only")
    files = frozenset((Path(file), Label[label.upper()]) for file, label in row.get("files", {}).items())
    if not all(file.is_absolute() for file, _ in files):
        raise ValueError("files")
    return Rule(Path(row["project"]), Label[row["label"].upper()], frozenset(row["stopped"]),
                Network[row.get("network", "any").upper()], alone, files)


def _strictest(project: Path, rules: Sequence[Rule]) -> Rule:
    return Rule(project, max(rule.label for rule in rules), frozenset().union(*(rule.stopped for rule in rules)),
                max(rule.network for rule in rules), any(rule.project_only for rule in rules),
                frozenset().union(*(rule.files for rule in rules)))


def rules_of(project: Path, home: Path | None = None, environ: Mapping[str, str] | None = None) -> ProjectRules:
    """The rules that reach PROJECT. Raises RulesUnreadable."""
    real = project.resolve()
    here, own, others = Path(folded(real)), [], []
    for folder in own_folders(home or Path.home(), os.environ if environ is None else environ):
        for row in _rows(folder / LIST):
            rule = _rule(row)
            there = Path(folded(rule.project))
            if there == here:
                own.append(rule)
            elif here.is_relative_to(there) or there.is_relative_to(here):
                others.append(rule)
    if not own:
        return ProjectRules(Rule(real), tuple(others))
    return ProjectRules(_strictest(real, own), tuple(others))


def closed_files(home: Path, environ: Mapping[str, str]) -> tuple[Path, ...]:
    """The files and folders of every project whose label closes them to each model off this Mac. Raises RulesUnreadable."""
    rules = (_rule(row) for folder in own_folders(home, environ) for row in _rows(folder / LIST))
    return tuple(sorted({file for rule in rules for file, label in rule.files if label >= CLOSED}))


def stricter_projects(project: Path, home: Path, environ: Mapping[str, str]) -> tuple[tuple[Path, Label], ...]:
    """The projects with a rule of their own that is stricter than PROJECT's, also those inside it: closed to a session of
    PROJECT. PROJECT follows the rules of the folders around it, so none of those is here. Raises RulesUnreadable."""
    here = Path(folded(project.resolve()))
    rules = [_rule(row) for folder in own_folders(home, environ) for row in _rows(folder / LIST)]
    around = {Path(folded(rule.project)): rule.label for rule in sorted(rules, key=lambda rule: rule.label)
              if here.is_relative_to(folded(rule.project))}
    mine = max((*around.values(), *(() if here in around else (Label.PRIVATE,))))
    return tuple(sorted({(rule.project, rule.label) for rule in rules if rule.label > mine}))


def keep(rule: Rule, home: Path | None = None, environ: Mapping[str, str] | None = None) -> None:
    """Make RULE the only rule of its folder: the person's own decision."""
    from .owner_file import exclusive
    from .owner_file import replace as replace_file

    real = rule.project.resolve()
    row = {"project": str(real), "label": rule.label.name.lower(), "stopped": sorted(rule.stopped),
           "network": rule.network.word, "project_only": rule.project_only,
           "files": {str(file): rule.label_of(file).name.lower() for file, _ in sorted(rule.files)},
           "since": datetime.now(UTC).isoformat(timespec="seconds")}
    folders = own_folders(home or Path.home(), os.environ if environ is None else environ)
    # The place that counts first, so that no moment is without a rule.
    for folder in reversed(folders):
        with exclusive(folder, LIST):
            path = folder / LIST
            before = read(path)
            if before is None and folder != folders[-1]:
                continue
            rows = [kept for kept in _rows(path) if folded(Path(kept["project"])) != folded(real)]
            rows += [row] if folder == folders[-1] else []
            replace_file(path, before, canonical({"schema": _SCHEMA, "projects": rows}))
