"""The check of a proposal for a lab: which files may leave, and which never do, whoever says yes (SUB-1534).

Actor: whoever wrote the proposal. Operation: give exact files to one lab. Resource: the project's files. Authority:
none here. Every refusal is final: no yes opens a file with a stricter label, an off-limits file, a key, a line that is
marked "This Mac only", or a company that the person stopped. Only the project's own label can wait for the person's
yes, and "Local only" cannot.

Each file is read once, and what was read is what was looked at and hashed. A folder, a link and a file that is not text
are refused, because nobody could say what went out. It knows shapes of secrets only: a private idea in plain words, or
a private file that somebody copied into another one, passes. The person reads the list for that.
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterable
from pathlib import Path
from typing import Final

from . import company_blocks
from .lab_package import Package, PackageCode, PackageRefused, PackedFile, Proposal, proposal_of
from .limits import LIMITS
from .model_access import Route
from .off_limits import OffLimits, OffLimitsUnreadable, folded
from .project_file import ProjectFileRefusal, ProjectFileRefused, read
from .project_rules import CLOSED, Label, ProjectRules, RulesUnreadable, rules_of
from .secret_scan import readable
from .security_preferences import private_lines
from .share_check import Piece, ShareCode, ShareRefused, check_content
from .this_mac_only import Lines

__all__ = ("check", "clean", "read_proposal", "still_open")

_OURS: Final = ".synth"  # the start of each folder where Synth Code and the notebook keep things in a project
_HISTORY: Final = ".git"
_CODES: Final = {ShareCode.OFF_LIMITS: PackageCode.OFF_LIMITS, ShareCode.SECRET: PackageCode.SECRET}


def _refuse(code: PackageCode, cause: str) -> PackageRefused:
    return PackageRefused(code, "package_check", cause)


def _at(root: Path, path: str) -> Path:
    """The real file PATH in ROOT. Raises PackageRefused."""
    named = root / path
    if any(part.lower() == _HISTORY or part.lower().startswith(_OURS) for part in Path(path).parts):
        raise _refuse(PackageCode.FILE, f"{path} is history or something that Synth Code keeps")
    try:
        real, facts = named.resolve(strict=True), named.lstat()
    except (OSError, RuntimeError) as error:
        raise _refuse(PackageCode.FILE, f"{path} is not there") from error
    if real != named:
        raise _refuse(PackageCode.FILE, f"{path} goes through a link. Name the file itself")
    if stat.S_ISDIR(facts.st_mode):
        raise _refuse(PackageCode.FILE, f"{path} is a folder. Name each file")
    if not stat.S_ISREG(facts.st_mode) or facts.st_nlink != 1:
        raise _refuse(PackageCode.FILE, f"{path} is not an ordinary file, or has a second name elsewhere")
    return real


def _bytes(root: Path, path: str, limit: int) -> bytes:
    try:
        content = read(root, path, limit=limit)
    except ProjectFileRefused as refused:
        code = {ProjectFileRefusal.TOO_LARGE: PackageCode.TOO_LARGE, ProjectFileRefusal.LABELLED: PackageCode.LABEL}
        raise _refuse(code.get(refused.code, PackageCode.FILE), f"{path} · {refused.code.words}") from refused
    if content is None:
        raise _refuse(PackageCode.FILE, f"{path} is not there")
    return content


def _own_label(rules: ProjectRules) -> Label:
    """The label of the project itself, from its own rule and those of the folders around it."""
    here = Path(folded(rules.own.project))
    return max(rule.label for rule in rules.all if here.is_relative_to(folded(rule.project)))


def _open_label(root: Path, path: str, rules: ProjectRules, label: Label) -> None:
    """Refuse a file that the person guards more than its project, or that only a model on this Mac may get."""
    inside = [(rule.project, rule.label) for rule in rules.all if not root.is_relative_to(rule.project)]
    given = [(place, own) for rule in rules.all for place, own in rule.files]
    if any((own > label or (place, own) in given and own >= CLOSED) and OffLimits(labelled=(place,)).by_label(root / path)
           for place, own in (*inside, *given)):
        raise _refuse(PackageCode.LABEL, f"{path} has a stricter label than its project")


def _open_lab(lab: Route, rules: ProjectRules, label: Label) -> None:
    companies = lab.trust.companies
    if label is Label.SECRET:
        raise _refuse(PackageCode.LAB, "This project is Local only, so no lab gets a package of it")
    if any(company.id == "unknown" for company in companies):
        raise _refuse(PackageCode.LAB, f"Nobody knows who gets what is sent to {lab.label}")
    if (blocked := company_blocks.reason((company.id, company.name) for company in companies)) is not None:
        raise _refuse(PackageCode.LAB, blocked)
    if stopped := [company.name for company in companies if company.id in rules.stopped]:
        raise _refuse(PackageCode.LAB, f"You stopped {', '.join(stopped)} here")


def clean(root: Path, pieces: tuple[Piece, ...]) -> None:
    """Refuse what no yes lets out, wherever it stands: in a file, in the task or in a file's name."""
    try:
        check_content(root, pieces)
    except ShareRefused as refused:
        raise _refuse(_CODES.get(refused.code, PackageCode.UNREADABLE), refused.cause) from refused
    try:
        kept = Lines(private_lines(root))
    except ProjectFileRefused as refused:
        raise _refuse(PackageCode.UNREADABLE, f"SECURITY.md · {refused.code.words}") from refused
    for piece in pieces:
        if (text := readable(piece.content)) is None:
            raise _refuse(PackageCode.NOT_TEXT, f"{piece.name} is not text, so a secret in it would not be found")
        if kept.out_of(text) != text:
            raise _refuse(PackageCode.THIS_MAC, f"{piece.name} has a line that your SECURITY.md keeps on this Mac")


def _named(proposal: Proposal) -> Iterable[tuple[str, str, str | None]]:
    """Each file for the lab: its name there, the file here, and why it is a stand-in."""
    yield from ((path, path, None) for path in proposal.files)
    yield from ((row.path, row.use, row.why) for row in proposal.stand_ins)


def _is_the_real_one(root: Path, path: str, content: bytes, closed: OffLimits) -> bool:
    """Whether a stand-in for PATH holds the same as the file it stands in for. A closed file is not opened to see."""
    if closed.holding(root / path) is not None:
        return False
    try:
        return read(root, path, limit=len(content)) == content
    except ProjectFileRefused:
        return False


def _today(root: Path, lab: Route) -> tuple[ProjectRules, Label, OffLimits]:
    """The person's rules as they are now, if they let LAB have a package of ROOT at all. Raises PackageRefused."""
    try:
        rules = rules_of(root)
        label = _own_label(rules)
        _open_lab(lab, rules, label)
        return rules, label, OffLimits.here(root)
    except (RulesUnreadable, OffLimitsUnreadable) as error:
        raise _refuse(PackageCode.UNREADABLE, str(error)) from error


def still_open(package: Package) -> None:
    """Refuse when a rule that came after the yes closes PACKAGE: tighter holds at once. Raises PackageRefused."""
    rules, label, closed = _today(package.project, package.lab)
    if label is not package.label:
        raise _refuse(PackageCode.CHANGED, "The project has another label since you allowed the package. Look at it again")
    for file in package.files:
        _open_label(package.project, file.source, rules, label)
        if (reason := closed.why(package.project / file.source)) is not None:
            raise _refuse(PackageCode.OFF_LIMITS, f"{file.source} is {reason}")


def check(project: Path, proposal: Proposal) -> Package:
    """PROPOSAL as a package of PROJECT, if all of it may leave. Raises PackageRefused."""
    root = project.resolve()
    rules, label, closed = _today(root, proposal.lab)
    files, pieces, left = [], [], LIMITS.lab_package_bytes_max
    for path, source, why in _named(proposal):
        real = _at(root, source)
        _open_label(root, source, rules, label)
        if (reason := closed.why(real)) is not None:
            raise _refuse(PackageCode.OFF_LIMITS, f"{source} is {reason}")
        if any(Path(folded(Path(source))).is_relative_to(folded(Path(stays.path))) for stays in proposal.left_out):
            raise _refuse(PackageCode.FILE, f"The proposal says that {source} stays here, and also sends it")
        content = _bytes(root, source, left)
        if why is not None and _is_the_real_one(root, path, content, closed):
            raise _refuse(PackageCode.FILE, f"The stand-in for {path} is the real file")
        left -= len(content)
        files.append(PackedFile(path, source, hashlib.sha256(content).hexdigest(), len(content), os.access(real, os.X_OK), why,
                                path in proposal.protected))
        pieces.append(Piece(source, content, real))
    names = "\n".join(file.path for file in files)
    clean(root, (Piece("The task", proposal.task.encode()), Piece("A file name", names.encode()), *pieces))
    return Package(root, label, proposal.lab, proposal.by, proposal.task, tuple(sorted(files, key=lambda file: file.path)), proposal.left_out,
                   proposal.check)


def read_proposal(project: Path, name: str) -> Proposal:
    """The proposal in the file NAME of PROJECT. Raises PackageRefused."""
    root = project.resolve()
    path = str(Path(name).relative_to(root)) if Path(name).is_relative_to(root) else name
    proposal = proposal_of(_proposal_text(root, path))
    if any(folded(Path(source)) == folded(Path(path)) for _, source, _ in _named(proposal)):
        raise _refuse(PackageCode.FILE, "The proposal says what stays here, so it does not go to the lab")
    return proposal


def _proposal_text(root: Path, path: str) -> str:
    _at(root, path)
    if (text := readable(_bytes(root, path, LIMITS.lab_package_proposal_bytes_max))) is None:
        raise _refuse(PackageCode.PROPOSAL, f"{path} is not text")
    return text
