"""What a lab's model may see of a project, and nothing else: exact files, the task and stand-ins (SUB-1534).

A proposal is a small TOML file in the project. The person or any agent can write it, and it has no authority: it only
names what it wants. `lab_package_check` reads the named files and refuses what may not leave. The result is a
:class:`Package`, and the person's yes holds for its digest alone. An agent that writes one asks its own model under the
project's rule, as always.

    by = "Core"         # what the writer says of itself; the card says that nobody checked it
    task = "Prove the lemma in Main.lean"
    files = ["Main.lean", "check.sh"]
    protected = ["check.sh"]   # a patch that changes one does not come back
    check = ["sh", "check.sh"] # runs in a new box on what comes back, before the person decides
    [lab]
    provider = "chatgpt-subscription"
    model = "gpt-6.3-astra"
    [[stand_in]]        # `use` goes to the lab under the name `path`
    path = "data/customers.csv"
    use = "lab/customers.csv"
    why = "real names"
    [[left_out]]        # only the person reads this
    path = "notes/ideas.md"
    why = "unpublished"
"""

from __future__ import annotations

import hashlib
import tomllib
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

from .model_access import Route
from .plain_file import canonical
from .project_rules import Label

__all__ = ("LeftOut", "Package", "PackageCode", "PackageRefused", "PackedFile", "Proposal", "StandIn", "proposal_of")


class PackageCode(StrEnum):
    """Why there is no package, or no yes to it."""

    PROPOSAL = "package_proposal_invalid"
    PATH = "package_path_invalid"
    FILE = "package_file_refused"
    LABEL = "package_closed_by_label"
    OFF_LIMITS = "package_off_limits"
    SECRET = "package_holds_secret"
    THIS_MAC = "package_holds_this_mac_only"
    NOT_TEXT = "package_not_text"
    TOO_LARGE = "package_too_large"
    LAB = "package_lab_closed"
    UNREADABLE = "package_rules_unreadable"
    CHANGED = "package_changed"
    NEEDS_PERSON = "package_needs_person"
    LIST = "package_list_unusable"


class PackageRefused(ValueError):
    """Nothing was approved and nothing left. The message names a file and a line, never a secret."""

    def __init__(self, code: PackageCode, stage: str, cause: str) -> None:
        self.code, self.stage, self.cause = code, stage, cause
        super().__init__(cause)


@dataclass(frozen=True, slots=True)
class StandIn:
    path: str  # the name that the lab sees
    use: str  # the project's file that goes there
    why: str


@dataclass(frozen=True, slots=True)
class LeftOut:
    path: str
    why: str


@dataclass(frozen=True, slots=True)
class Proposal:
    """What somebody wants to give to a lab. Nothing in it was checked but its form."""

    by: str
    task: str
    lab: Route
    files: tuple[str, ...]
    protected: tuple[str, ...] = ()
    stand_ins: tuple[StandIn, ...] = ()
    left_out: tuple[LeftOut, ...] = ()
    check: tuple[str, ...] | None = None  # a program and its arguments


@dataclass(frozen=True, slots=True)
class PackedFile:
    """One file as the lab gets it. `source` is where its bytes were read, and is not for the lab."""

    path: str
    source: str
    sha256: str
    size: int
    executable: bool
    stands_in: str | None = None  # why the real file stays here
    protected: bool = False  # the copy back refuses a patch that changes it

    def wire(self) -> dict[str, object]:
        return {"path": self.path, "source": self.source, "sha256": self.sha256, "bytes": self.size,
                "executable": self.executable, "stands_in": self.stands_in, "protected": self.protected}


@dataclass(frozen=True, slots=True)
class Package:
    """A proposal that passed every check. `digest` names exactly this one."""

    project: Path
    label: Label  # the project's own, which the person's yes sets aside for this package
    lab: Route
    by: str
    task: str
    files: tuple[PackedFile, ...]
    left_out: tuple[LeftOut, ...]
    check: tuple[str, ...] | None = None

    def wire(self) -> dict[str, object]:
        """All that the yes is bound to, with the companies and ratings that the person saw."""
        return {"project": str(self.project), "label": self.label.name.lower(),
                "lab": {"provider": self.lab.provider, "model": self.lab.model, "line": self.lab.line,
                        "companies": [company.id for company in self.lab.trust.companies]},
                "by": self.by, "task": self.task, "files": [file.wire() for file in self.files],
                "left_out": [{"path": left.path, "why": left.why} for left in self.left_out],
                "check": None if self.check is None else list(self.check)}

    @classmethod
    def of_wire(cls, wire: Mapping[str, Any]) -> Package:
        """The package that WIRE was made from. Its companies and ratings are those of today, so another digest than the
        one that was kept means that they changed."""
        files = tuple(PackedFile(row["path"], row["source"], row["sha256"], row["bytes"], row["executable"], row["stands_in"],
                                 row["protected"]) for row in wire["files"])
        return cls(Path(wire["project"]), Label[wire["label"].upper()], Route(wire["lab"]["provider"], wire["lab"]["model"]),
                   wire["by"], wire["task"], files, tuple(LeftOut(**row) for row in wire["left_out"]),
                   None if wire["check"] is None else tuple(wire["check"]))

    def proposal(self, *more: str) -> Proposal:
        """What this package was made from, with the files MORE."""
        return Proposal(self.by, self.task, self.lab, (*(file.path for file in self.files if file.stands_in is None), *map(_name, more)),
                        tuple(file.path for file in self.files if file.protected),
                        tuple(StandIn(file.path, file.source, file.stands_in) for file in self.files if file.stands_in is not None),
                        self.left_out, self.check)

    @property
    def digest(self) -> str:
        return hashlib.sha256(canonical(self.wire())).hexdigest()


def _refuse(code: PackageCode, cause: str) -> PackageRefused:
    return PackageRefused(code, "package_proposal", cause)


def _text(row: Mapping[str, object], name: str) -> str:
    text = row[name]
    if not isinstance(text, str) or not text.strip():
        raise _refuse(PackageCode.PROPOSAL, f"{name} must be a text that is not empty")
    return text


def _rows(document: Mapping[str, object], name: str, fields: frozenset[str]) -> list[Mapping[str, object]]:
    rows = document.get(name, [])
    if not isinstance(rows, list) or not all(isinstance(row, dict) and set(row) == fields for row in rows):
        raise _refuse(PackageCode.PROPOSAL, f"each {name} takes {', '.join(sorted(fields))}")
    return rows


def _name(path: str) -> str:
    """PATH, relative to the project and written in one way only (`BoxPath` in `src/agent_box.rs`)."""
    if any(unicodedata.category(sign).startswith("C") for sign in path) or any(part in ("", ".", "..") for part in path.split("/")):
        raise _refuse(PackageCode.PATH, f"Name each file by its path in the project · {path!r}")
    return path


def _one_place_each(paths: Iterable[str]) -> None:
    """Two names that are one file on some disk, or a file where another needs a folder, would hide one of them."""
    seen = sorted(unicodedata.normalize("NFC", path).casefold() for path in paths)
    taken = set(seen)
    if len(taken) != len(seen) or any("/".join(parts[:end]) in taken for path in seen for parts in (path.split("/"),)
                                      for end in range(1, len(parts))):
        raise _refuse(PackageCode.PATH, "Two files of the package have the same place")


def _command(document: Mapping[str, object]) -> tuple[str, ...] | None:
    """The check as a program and its arguments. No shell reads it."""
    if (words := document.get("check")) is None:
        return None
    if not isinstance(words, list) or not words or not all(isinstance(word, str) for word in words) or not words[0].strip() or any(
            unicodedata.category(sign).startswith("C") for word in words for sign in word):
        raise _refuse(PackageCode.PROPOSAL, "check is a program and its arguments, each a text on one line")
    return tuple(words)


_FIELDS: Final = frozenset({"by", "task", "lab", "files", "protected", "stand_in", "left_out", "check"})


def proposal_of(text: str) -> Proposal:
    """Raises PackageRefused."""
    try:
        document = tomllib.loads(text)
        if not {"by", "task", "lab"} <= set(document) <= _FIELDS:
            raise _refuse(PackageCode.PROPOSAL, "it takes by, task, lab, files, protected, stand_in, left_out and check")
        lab, files, protected = document["lab"], document.get("files", []), document.get("protected", [])
        if not isinstance(lab, dict) or set(lab) != {"provider", "model"}:
            raise _refuse(PackageCode.PROPOSAL, "lab takes provider and model")
        if not all(isinstance(names, list) and all(isinstance(name, str) for name in names) for names in (files, protected)):
            raise _refuse(PackageCode.PROPOSAL, "files and protected are lists of paths")
        made = Proposal(
            _text(document, "by"), _text(document, "task"), Route(_text(lab, "provider"), _text(lab, "model")),
            tuple(map(_name, files)), tuple(protected),
            tuple(StandIn(_name(_text(row, "path")), _name(_text(row, "use")), _text(row, "why"))
                  for row in _rows(document, "stand_in", frozenset({"path", "use", "why"}))),
            tuple(LeftOut(_text(row, "path"), _text(row, "why")) for row in _rows(document, "left_out", frozenset({"path", "why"}))),
            _command(document))
    except tomllib.TOMLDecodeError as error:
        raise _refuse(PackageCode.PROPOSAL, f"The proposal is not TOML · {error}") from error
    if not made.files and not made.stand_ins:
        raise _refuse(PackageCode.PROPOSAL, "it names no file")
    if other := sorted(set(made.protected) - {*made.files, *(row.path for row in made.stand_ins)}):
        raise _refuse(PackageCode.PROPOSAL, f"protected names a file that is not in the package · {other[0]}")
    _one_place_each((*made.files, *(row.path for row in made.stand_ins)))
    return made
