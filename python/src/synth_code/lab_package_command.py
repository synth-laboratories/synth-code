"""`/box package`: the person reads what a lab would get, and says yes to exactly that (SUB-1534).

The card lists every file with its size and who receives it. A typed yes carries the card's code, and the app's button
its digest, so a file, a task, a label or a company that changed after the card was shown needs a new card. No agent
tool leads here. A yes sends nothing: it is kept for the session that will be made from the package.
"""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any, Final, TextIO

from . import lab_package_approvals as approvals
from . import sent_log
from .agent_box import count
from .approval_marks import visible
from .client import bound_workspace
from .lab_package import Package, PackageCode, PackageRefused, PackedFile
from .lab_package_check import check, read_proposal
from .model_access import Route
from .project_rules import Label
from .share_check import CODE_LETTERS, Card, split_yes

__all__ = ("USAGE", "allowed", "card", "check_lines", "command", "file_lines", "for_app", "run_cli")

USAGE: Final = "Usage: /box package [PROPOSAL.toml|add CODE PATH|remove CODE|sent]"
_YES: Final = "yes"
_REMOVE: Final = "remove "
_ADD: Final = "add "
_SENT: Final = "sent"
_LABELS: Final = {Label.PUBLIC: "Public", Label.PRIVATE: "Private", Label.NO_TRAINING: "No training"}
_NONE: Final = "No package is approved here"


def _size(length: int) -> str:
    return f"{length:,} bytes"


def _file(file: PackedFile, was: Package | None) -> str:
    new = "" if was is None or file.path in {old.path for old in was.files} else "NEW · "
    return "  " + new + " · ".join(filter(None, (file.path, _size(file.size), "a program" if file.executable else None,
                                                "protected" if file.protected else None)))


def file_lines(package: Package, was: Package | None = None) -> list[str]:
    """Every file that goes in, for the card and for the question of `/box start`."""
    return [_file(file, was) if file.stands_in is None
            else f"{_file(file, was)} · in place of the real file, {file.stands_in} · read it in {file.source}" for file in package.files]


def check_lines(package: Package) -> list[str]:
    """What runs on the changes that come back, for the same two cards."""
    if package.check is None:
        return ["No check is named, so nothing is checked when the changes come back"]
    open_ones = [file.path for file in package.files if file.path in package.check and not file.protected]
    return [f"Check · {shlex.join(package.check)} · runs on the changes that come back, in a new box with no network and no key",
            *(f"{path} is not protected, so the lab can change what this check does" for path in open_ones)]


def card(package: Package, was: Package | None = None) -> Card:
    """All that the person's yes is for. WAS is the allowed package that this one adds a file to."""
    lines = [f"Who gets it · {package.lab.line}",
             f"Project · {package.project.name} · {_LABELS[package.label]}"]
    if package.label is Label.NO_TRAINING:
        lines.append(f"This project is on No training. A yes lets {_names(package)} get these files, for this package only")
    lines += ["A yes opens nothing else: no other file, model or package. It holds until you remove the package",
              f"What is sent · {count(len(package.files), 'file')} · {_size(sum(file.size for file in package.files))}",
              *file_lines(package, was)]
    if any(file.protected for file in package.files):
        lines.append("Protected · a patch that changes such a file is refused")
    lines += check_lines(package)
    lines += ["Stays here", *(f"  {left.path} · {left.why}" for left in package.left_out), "  Every other file of this project",
              "The task, sent as it stands here", *(f"  {line}" for line in package.task.splitlines()),
              f"Written by · {package.by} · the proposal says so, nobody checked it",
              "Known shapes of keys were looked for. An idea or a name in plain words is not found, so read the files",
              "The companies see all that is sent, and it cannot be called back"]
    return Card(f"Allow this package for {package.lab.label}", "\n".join(visible(line) for line in lines), package.digest)


def _names(package: Package) -> str:
    return " and ".join(company.name for company in package.lab.trust.companies)


def _seen(client: Any, words: str) -> tuple[Package, Card]:
    """The package that WORDS ask about: a proposal's, or an allowed one with one more file."""
    project = _project(client)
    if not words.startswith(_ADD):
        package = check(project, read_proposal(project, words))
        return package, card(package)
    code, _, path = words.removeprefix(_ADD).strip().partition(" ")
    was = _allowed(project, code)
    package = check(project, was.proposal(path.strip()))
    return package, card(package, was)


def allowed(client: Any, code: str) -> Package:
    """The allowed package with CODE, if it may still go to its lab. Raises PackageRefused."""
    project = _project(client)
    return approvals.require(project, _allowed(project, code).digest)


def _allowed(project: Path, code: str) -> Package:
    """The one allowed package whose digest starts with CODE."""
    found = [package for digest, package in approvals.approved(project).items() if len(code) >= CODE_LETTERS and digest.startswith(code)]
    if len(found) != 1:
        raise PackageRefused(PackageCode.NEEDS_PERSON, "package_approval", f"{_NONE} with the code {code}")
    return found[0]


def _project(client: Any) -> Path:
    if client.viewer is not None:
        raise PackageRefused(PackageCode.NEEDS_PERSON, "package_approval", "Only the owner's own window can do this")
    return bound_workspace(client)


def _approve(package: Package) -> str:
    approvals.approve(package)
    code = card(package).code
    return ("Allowed: this package, for this model. Nothing was sent\n"
            f"Use it in a new session: /box start package {code}\nTo take it back: /box package remove {code}")


def _listing(client: Any) -> str:
    rows = [f"{digest[:CODE_LETTERS]} · {count(len(package.files), 'file')} · {package.lab.line}"
            for digest, package in approvals.approved(_project(client)).items()]
    return "\n".join((*(("Allowed packages", *map(visible, rows)) if rows else (_NONE,)), USAGE))


def _sent(client: Any) -> str:
    """Which files each company got by a package of this project."""
    try:
        rows = [row for row in sent_log.sent(_project(client)) if row.package is not None]
    except sent_log.SentLogUnusable as unusable:
        raise PackageRefused(PackageCode.LIST, "package_record", str(unusable)) from unusable
    lines = []
    for row in rows:
        names = " and ".join(company.name for company in Route(row.provider, row.model).trust.companies)
        lines += [f"{names} · {row.model} · package {row.package.digest[:CODE_LETTERS]} · {count(row.count, 'request')} · last {row.last}",
                  *(f"  {path} · {_size(size)} · sha256 {sha256}" for path, sha256, size in row.package.files)]
    return "\n".join(map(visible, lines)) or "No file of a package was sent from here"


def _other(client: Any, typed: str) -> str | None:
    """What needs no question: the list, and taking a yes back. None for a proposal."""
    if not typed:
        return _listing(client)
    if typed == _SENT:
        return _sent(client)
    if typed.startswith(_REMOVE):
        code = typed.removeprefix(_REMOVE).strip()
        gone = approvals.remove(_project(client), code) if len(code) >= CODE_LETTERS else 0
        return "No longer allowed. What was sent stays sent" if gone else _NONE
    return None


def command(rest: str, client: Any) -> str:
    """`/box package …`, typed by the person."""
    name, code = split_yes(rest)
    if (said := _other(client, name)) is not None:
        return said
    package, seen = _seen(client, name)
    if code is not None:
        if code != seen.code:
            raise PackageRefused(PackageCode.CHANGED, "package_approval", "It is not what you agreed to. Look at it again")
        return _approve(package)
    return f"{seen.title}?\n{seen.text}\nTo allow it, type /box package {name} {_YES} {seen.code}"


def for_app(typed: str, client: Any, allow: str | None) -> dict[str, object]:
    """The app's `/box package WORDS`: a question to answer, or a text. A refusal is a text too: as an error the app
    would show no more than its code, and the person has to know which file it is."""
    try:
        return _for_app(typed.strip(), client, allow)
    except PackageRefused as refused:
        return {"text": f"Not allowed\n{refused}"}


def _for_app(name: str, client: Any, allow: str | None) -> dict[str, object]:
    if (said := _other(client, name)) is not None:
        return {"text": said}
    package, seen = _seen(client, name)
    if allow is None:
        return {"question": {"title": seen.title, "text": seen.text, "shown": seen.shown, "yes": "Allow"}}
    if allow != seen.shown:
        raise PackageRefused(PackageCode.CHANGED, "package_approval", "It is not what you agreed to. Look at it again")
    return {"text": _approve(package)}


def run_cli(typed: str, client: Any, answers: TextIO, out: TextIO) -> None:
    """`synth-code box package …`. Only a person at a terminal says yes."""
    name = typed.strip()
    if (said := _other(client, name)) is not None:
        out.write(f"{said}\n")
        return
    _, seen = _seen(client, name)
    if not (answers.isatty() and out.isatty()):
        raise PackageRefused(PackageCode.NEEDS_PERSON, "package_approval", "Say yes to this from a terminal")
    out.write(f"{seen.title}?\n{seen.text}\nType {_YES} to allow it: ")
    out.flush()
    if answers.readline().strip().lower() != _YES:
        out.write("Not done\n")
        return
    package, now = _seen(client, name)  # the answer took time
    if now.shown != seen.shown:
        raise PackageRefused(PackageCode.CHANGED, "package_approval", "It changed while you read it. Look at it again")
    out.write(f"{_approve(package)}\n")
