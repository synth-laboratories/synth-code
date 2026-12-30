"""The one check before a person's content goes to Synth Cloud or to other people (SUB-1547).

Actor: a person who shares; an agent, Manager, an automation or an outside client only asks for one. Operation: send
exactly these bytes. Resource: a page, a pinned panel, a repository package or a message, with the project it is from.
Authority: the project's rule, the off-limits list and the secret scan refuse, and nobody's yes changes that. What is
left waits for the person's yes to a card. The card names who can see it and shows what is sent, and the yes holds a
digest of exactly that: other bytes, another project, another rule or other readers need a new yes.

Each share stands in the record of what was sent before it leaves. It does not know what a connected tool, a command
with network or a browser sends, nor a copy of an off-limits file that lies elsewhere.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, TextIO

if TYPE_CHECKING:
    from .project_rules import Label

__all__ = ("CODE_LETTERS", "Audience", "Card", "Consent", "Piece", "ShareCode", "ShareKind", "ShareRefused", "Sharing", "as_typed", "at_terminal",
           "check_content", "look", "require", "split_yes", "typed")


def __getattr__(name: str) -> Any:
    """Preserve attribute access to deferred policy/scan helpers without eager attach imports."""
    if name == "company_blocks":
        from . import company_blocks

        return company_blocks
    if name == "sent_log":
        from . import sent_log

        return sent_log
    if name == "visible":
        from .approval_marks import visible

        return visible
    if name in {"OffLimits", "OffLimitsUnreadable", "folded"}:
        from . import off_limits

        return getattr(off_limits, name)
    if name == "canonical":
        from .plain_file import canonical

        return canonical
    if name in {"Label", "RulesUnreadable", "rules_of"}:
        from . import project_rules

        return getattr(project_rules, name)
    if name in {"hits", "readable"}:
        from . import secret_scan

        return getattr(secret_scan, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

COMPANY: Final = "synth"
_PROVIDER: Final = "synth-cloud"
_YES: Final = "yes"
CODE_LETTERS: Final = 12


def _label_tables():
    from .project_rules import Label

    return (
        {Label.PUBLIC: "Public", Label.PRIVATE: "Private", Label.NO_TRAINING: "No training", Label.SECRET: "Local only"},
        frozenset({Label.NO_TRAINING, Label.SECRET}),
    )


class Audience(Enum):
    """Who can see what was sent."""

    ONLY_YOU = "Only you"
    ORGANIZATION = "Your organization"
    SYNTH = "The people at Synth"
    PUBLIC = "Public, anyone"


class ShareKind(Enum):
    """What the person does, and how the record of what was sent names it."""

    PUBLISH = ("Publish", "Published page")
    PIN = ("Pin", "Pinned panel")
    SHARE = ("Share", "Shared page")
    REPOSITORY = ("Send", "Repository package")
    FEEDBACK = ("Send", "Feedback")

    @property
    def verb(self) -> str:
        return self.value[0]

    @property
    def noun(self) -> str:
        return self.value[1]


class ShareCode(StrEnum):
    LABEL = "share_closed_by_label"
    STOPPED = "share_company_stopped"
    OFF_LIMITS = "share_off_limits"
    SECRET = "share_holds_secret"
    UNREADABLE = "share_rules_unreadable"
    NOT_RECORDED = "share_not_recorded"
    NEEDS_PERSON = "share_needs_person"
    NOT_AGREED = "share_not_agreed"
    CHANGED = "share_changed"


@dataclass(frozen=True, slots=True)
class Card:
    """What the person reads. `shown` names exactly this share."""

    title: str
    text: str
    shown: str

    @property
    def code(self) -> str:
        """The start of `shown`, short enough to type."""
        return self.shown[:CODE_LETTERS]


class ShareRefused(ValueError):
    """Nothing was sent. The message names a file and a line, never a secret."""

    service = "synth_code_share"

    def __init__(self, code: ShareCode, stage: str, cause: str, card: Card | None = None) -> None:
        self.code, self.stage, self.cause, self.card = code, stage, cause, card
        super().__init__(f"Not sent · {cause}")

    def payload(self) -> dict[str, str]:
        return {"service": self.service, "stage": self.stage, "code": self.code.value, "detail": str(self)}


@dataclass(frozen=True, slots=True)
class Piece:
    """One part of what is sent. SOURCE is the file it was read from, if there is one."""

    name: str
    content: bytes
    source: Path | None = None


@dataclass(frozen=True, slots=True)
class Sharing:
    """One share, worked out but not made."""

    kind: ShareKind
    project: Path
    audience: Audience
    name: str  # what the person calls it
    pieces: tuple[Piece, ...]


@dataclass(frozen=True, slots=True)
class Consent:
    """The person whose project it is. ANSWER shows a card and returns the `shown` they agreed to, or None."""

    project: Path
    answer: Callable[[Card], str | None]


def _refuse(code: ShareCode, cause: str) -> ShareRefused:
    return ShareRefused(code, "share_check", cause)


def _off_limits(project: Path, pieces: tuple[Piece, ...]) -> None:
    from .off_limits import OffLimits, OffLimitsUnreadable, folded
    from .secret_scan import readable

    try:
        closed = OffLimits.here(project)
    except OffLimitsUnreadable as error:
        raise _refuse(ShareCode.UNREADABLE, str(error)) from error
    for path in (project, *(piece.source for piece in pieces if piece.source is not None)):
        if (folder := closed.holding(path)) is not None:
            raise _refuse(ShareCode.OFF_LIMITS, f"{path} is off limits · {folder}")
    for folder in closed.folders:
        named = re.compile(re.escape(folded(folder)) + r"(?![\w-])")
        for piece in pieces:
            if named.search((readable(piece.content) or piece.content.decode("latin-1")).lower()):
                raise _refuse(ShareCode.OFF_LIMITS, f"{piece.name} names a file in an off-limits folder · {folder}")


def check_content(project: Path, pieces: tuple[Piece, ...]) -> None:
    """Refuse PIECES that lie in or name an off-limits folder, or seem to hold a secret. Raises ShareRefused."""
    from .secret_scan import hits

    _off_limits(project, pieces)
    for piece in pieces:
        if found := hits(piece.content):
            places = ", ".join(f"line {hit.line} ({hit.kind.replace('_', ' ')})" for hit in found)
            raise _refuse(ShareCode.SECRET, f"{piece.name} seems to hold a secret · {places}")


def _check(sharing: Sharing) -> tuple[Label, Card]:
    from . import company_blocks
    from .project_rules import RulesUnreadable, rules_of

    labels, closed = _label_tables()
    try:
        rules = rules_of(sharing.project)
        blocked = company_blocks.reason(((COMPANY, "Synth"),))
    except RulesUnreadable as error:
        raise _refuse(ShareCode.UNREADABLE, str(error)) from error
    if rules.label in closed:
        raise _refuse(ShareCode.LABEL, f"{rules.own.project.name} is {labels[rules.label]} · /security")
    if blocked is not None:
        raise _refuse(ShareCode.STOPPED, blocked)
    if COMPANY in rules.stopped:
        raise _refuse(ShareCode.STOPPED, f"You stopped Synth in {rules.own.project.name} · /security")
    check_content(sharing.project, sharing.pieces)
    return rules.label, _card(sharing, rules.label)


def _card(sharing: Sharing, label: Label) -> Card:
    from .approval_marks import visible
    from .plain_file import canonical
    from .secret_scan import readable

    labels, _ = _label_tables()
    title = f"{sharing.kind.verb} {sharing.name} to Synth Cloud?"
    texts = {piece.name: readable(piece.content) for piece in sharing.pieces}
    lines = [f"Who can see it · {sharing.audience.value}", f"Project · {sharing.project.resolve().name} · {labels[label]}",
             *(f"Sent · {visible(piece.name)} · {len(piece.content):,} bytes" for piece in sharing.pieces)]
    if packed := [name for name, text in texts.items() if text is None]:
        lines.append(f"Not text, so a secret in it would not be found · {', '.join(map(visible, packed))}")
    lines.append("What was sent cannot be called back")
    if sharing.kind is not ShareKind.REPOSITORY:  # The app opens a package page by page.
        lines += [part for name, text in texts.items() for part in ("", f"{visible(name)}:", *map(visible, (text or "").splitlines()))]
    text = "\n".join(lines)
    exact = {"title": title, "text": text, "project": str(sharing.project.resolve()), "label": label.name,
             "pieces": [[piece.name, str(piece.source or ""), hashlib.sha256(piece.content).hexdigest()] for piece in sharing.pieces]}
    return Card(title, text, hashlib.sha256(canonical(exact)).hexdigest())


def look(sharing: Sharing) -> Card:
    """The card of SHARING, for a client that shows it first. Raises ShareRefused."""
    return _check(sharing)[1]


def require(sharing: Sharing, answer: Callable[[Card], str | None]) -> None:
    """Return when the person agreed to exactly SHARING and the record names it. Raises ShareRefused."""
    from . import sent_log

    _, card = _check(sharing)
    agreed = answer(card)
    if agreed is None:
        raise ShareRefused(ShareCode.NOT_AGREED, "share_approval", "you did not agree to it", card)
    # The answer took time: the rules, the lists and what is sent are read again.
    label, now = _check(sharing)
    if agreed not in (now.shown, now.code):
        raise ShareRefused(ShareCode.CHANGED, "share_approval", "it is not what you agreed to. Look at it again", now)
    try:
        sent_log.record(sharing.project, "request", _PROVIDER, f"{sharing.kind.noun} · {sharing.audience.value}", label, (COMPANY,),
                        rule=f"share_card:{now.code}")
    except sent_log.SentLogUnusable as error:
        raise ShareRefused(ShareCode.NOT_RECORDED, "share_record", str(error)) from error


def split_yes(rest: str) -> tuple[str, str | None]:
    """`WORDS yes CODE` as the person typed it: the words, and the code of the card they read."""
    words, yes, code = rest.strip().rpartition(f" {_YES} ")
    return (words, code) if yes and re.fullmatch(rf"[0-9a-f]{{{CODE_LETTERS}}}", code) else (rest.strip(), None)


def typed(project: Path, code: str | None) -> Consent:
    """The person at the session's own terminal, who typed CODE after a card, or nothing yet."""
    return Consent(project, lambda _: code)


def as_typed(project: Path) -> Consent:
    """For a message that the person typed in this window to be sent: it is all that is sent, so they saw it."""
    return Consent(project, lambda card: card.shown)


def at_terminal(project: Path, answers: TextIO, shown: TextIO) -> Consent:
    """A person at a terminal. A program that has none, such as an agent's command, starts no share."""
    if not (answers.isatty() and shown.isatty()):
        raise ShareRefused(ShareCode.NEEDS_PERSON, "share_approval", "only a person at a terminal can share")

    def answer(card: Card) -> str | None:
        shown.write(f"{card.text}\n\n{card.title}\nType {_YES} to send it: ")
        shown.flush()
        return card.shown if answers.readline().strip().lower() == _YES else None

    return Consent(project, answer)
