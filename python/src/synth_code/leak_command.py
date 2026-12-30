"""`/leak`: when something got out, see who got what, cut that company off, and replace the key (SUB-1548).

A block applies at once, in every project. To let a company in again, or to remove a stored key, the person first sees
what that does, and says yes to exactly that: they repeat it with `yes`, or press the button of the app's card, which
sends `shown`. Keys are named and never read or shown.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Final, TextIO

from . import company_blocks, held_keys, sent_log
from .approval_marks import visible
from .held_keys import HeldKey, HeldKeysUnreadable
from .home_paths import home_relative
from .model_access import Route
from .plain_file import canonical
from .project_rules import Label
from .route_trust import COMPANIES, UNKNOWN, Company
from .sent_log import Everywhere, Sent

__all__ = ("USAGE", "LeakRefused", "command", "for_app", "run_cli")

USAGE: Final = "Usage: /leak [COMPANY|block COMPANY|unblock COMPANY|remove-key COMPANY]"
_YES: Final = "yes"
_FOR_GOOD: Final = "What was sent cannot be called back"
_NOT_COVERED: Final = ("Not on this list, and a block does not stop it: commands with network, connected tools, the hosted Index and other "
                       "companies' programs. Turn a tool off with /mcp, and stop a command where it runs")
_OTHER_KEYS: Final = ("Not listed here: keys that commands may use, which synth-code command-keys shows, and keys in your shell, "
                      "in a project's files or in other programs")
_HOW: Final = "See one company with /leak COMPANY, or cut it off now with /leak block COMPANY"
_LABELS: Final = {Label.PUBLIC: "public", Label.PRIVATE: "private", Label.NO_TRAINING: "not for training", Label.SECRET: "secret"}


class LeakRefused(ValueError):
    """The words name no company, or nothing that can be done."""


class _Verb(StrEnum):
    SHOW = "show"
    BLOCK = "block"
    UNBLOCK = "unblock"
    REMOVE_KEY = "remove-key"


@dataclass(frozen=True, slots=True)
class _Asked:
    verb: _Verb
    company: Company


def _named(words: str) -> Company:
    wanted = words.strip().casefold().replace(" ", "-")
    known = (*COMPANIES, UNKNOWN)
    found = next((company for company in known if wanted in (company.id, company.name.casefold().replace(" ", "-"))), None)
    if found is None:
        raise LeakRefused(f"Unknown company · {visible(words.strip())} · one of {', '.join(company.id for company in known)}")
    return found


def _asked(words: str) -> _Asked:
    first, _, rest = words.strip().partition(" ")
    verb = next((verb for verb in _Verb if verb is not _Verb.SHOW and verb == first), None)
    if verb is None:
        return _Asked(_Verb.SHOW, _named(words))
    if not rest.strip():
        raise LeakRefused(USAGE)
    return _Asked(verb, _named(rest))


def _times(count: int) -> str:
    return f"{count:,} {'time' if count == 1 else 'times'}"


def _when(row: Sent) -> str:
    """The first and the last minute, in the person's own time zone."""
    first, last = (datetime.fromisoformat(at).astimezone().strftime("%Y-%m-%d %H:%M") for at in (row.first, row.last))
    return first if first == last else f"{first} to {last}"


def _got(record: Everywhere, company: Company) -> Iterator[tuple[Path, Sent]]:
    for project, rows in record.projects:
        yield from ((project, row) for row in rows if company.id in row.companies)


def _damaged(record: Everywhere) -> list[str]:
    return [f"This record cannot be read, so the list is not whole · {path}" for path in record.unreadable]


def _overview() -> str:
    record, blocked = sent_log.everywhere(), company_blocks.blocked()
    lines, idle = ["What went to which company, from every project"], []
    for company in (*COMPANIES, UNKNOWN):
        rows = list(_got(record, company))
        state = ["blocked"] if company.id in blocked else []
        if rows:
            projects = len({project for project, _ in rows})
            sent = [_times(sum(row.count for _, row in rows)), f"{projects} {'project' if projects == 1 else 'projects'}",
                    f"last {_when(max((row for _, row in rows), key=lambda row: row.last)).rpartition(' to ')[2]}"]
        elif state:
            sent = ["nothing on this list"]
        else:
            idle.append(company.name)
            continue
        lines.append(f"  {company.name} ({company.id}) · {' · '.join((*state, *sent))}")
    if idle:
        lines.append(f"  Nothing on this list · {', '.join(idle)}")
    return "\n".join((*lines, *_damaged(record), _FOR_GOOD, "What went out before Synth Code kept this list is missing",
                      _NOT_COVERED))


def _keys(company: Company) -> list[str]:
    try:
        keys = held_keys.held(company.id)
    except HeldKeysUnreadable as refused:
        return [str(refused)]
    lines = [f"Keys that Synth Code holds for {company.name}" if keys else f"Synth Code holds no key for {company.name}"]
    lines += [f"  {visible(key.name)} · {key.renew}" for key in keys]
    return [*lines, _OTHER_KEYS]


def _detail(company: Company) -> str:
    record = sent_log.everywhere()
    is_blocked = company.id in company_blocks.blocked()
    rows = [f"  {visible(home_relative(project))} · {visible(Route(row.provider, row.model).label)} · {_times(row.count)} · {_when(row)} · "
            f"files were {_LABELS[Label[row.label.upper()]]}{sent_log.secrets_out(row)}" for project, row in _got(record, company)]
    keys = _keys(company)
    lines = [f"{company.name} · {'blocked in every project' if is_blocked else 'not blocked'}",
             *(["Already sent", *rows] if rows else ["Nothing on this list"]), *_damaged(record), _FOR_GOOD, *keys,
             _NOT_COVERED]
    return "\n".join(lines)


def _typed(asked: _Asked) -> str:
    """:func:`_at_once` with the next steps in words. The app has a button for each."""
    lines, company = [_at_once(asked)], asked.company
    if asked.verb is not _Verb.UNBLOCK:
        is_blocked = company.id in company_blocks.blocked()
        lines.append(f"Let it in again with /leak unblock {company.id}" if is_blocked else f"Cut it off now with /leak block {company.id}")
        if any(key.remove is not None for key in _removable(company)):
            lines.append(f"Remove what Synth Code holds with /leak remove-key {company.id}")
    return "\n".join(lines)


def _removable(company: Company) -> tuple[HeldKey, ...]:
    try:
        return tuple(key for key in held_keys.held(company.id) if key.remove is not None)
    except HeldKeysUnreadable:
        return ()


def _card(asked: _Asked) -> dict[str, str]:
    """What the person reads before a yes. `shown` names exactly this."""
    company = asked.company
    if asked.verb is _Verb.UNBLOCK:
        title = f"Let {company.name} get text again"
        text = "Each project's own rule decides again, in every project"
    else:
        keys = _removable(company)
        if not keys:
            raise LeakRefused(f"Synth Code holds no key for {company.name} that it can remove")
        title = f"Remove what Synth Code holds for {company.name}"
        text = "\n".join((*(visible(key.name) for key in keys), "Removing a key here does not end it at the company. Do that too"))
    exact = {"title": title, "text": text, "blocked": sorted(company_blocks.blocked())}
    return {"title": title, "text": text, "shown": hashlib.sha256(canonical(exact)).hexdigest()}


def _block(company: Company) -> str:
    new = company_blocks.block(company.id)
    head = f"{'Blocked' if new else 'Already blocked'} in every project · {company.name}"
    return "\n".join((head, "Work that runs is refused at its next request. One that is on its way now still arrives", _detail(company)))


def _do(asked: _Asked) -> str:
    """Make the change that the person said yes to."""
    company = asked.company
    if asked.verb is _Verb.UNBLOCK:
        company_blocks.unblock(company.id)
        return f"No longer blocked · {company.name}\nEach project's own rule decides again · /security"
    lines = []
    for key in held_keys.held(company.id):
        if key.remove is not None:
            try:
                gone, why = key.remove(), "it is still there"
            except Exception as error:  # noqa: BLE001 -- whatever one removal meets, the person hears it and the others go on
                gone, why = False, type(error).__name__
            lines += [f"Removed · {visible(key.name)}" if gone else f"Not removed · {visible(key.name)} · {why}", f"  {key.renew}"]
    return "\n".join(lines)


def _needs_yes(asked: _Asked) -> bool:
    if asked.verb is _Verb.UNBLOCK:
        return asked.company.id in company_blocks.blocked()
    return asked.verb is _Verb.REMOVE_KEY


def _at_once(asked: _Asked) -> str:
    if asked.verb is _Verb.BLOCK:
        return _block(asked.company)
    return _detail(asked.company) if asked.verb is _Verb.SHOW else f"Not blocked · {asked.company.name}"


def command(rest: str) -> str:
    """`/leak …`, typed by the person."""
    words = rest.strip()
    if not words:
        return f"{_overview()}\n{_HOW}"
    asked = _asked(words.removesuffix(f" {_YES}"))
    if not _needs_yes(asked):
        return _typed(asked)
    shown = _card(asked)  # It refuses what cannot be done, also after a yes.
    if words.endswith(f" {_YES}"):
        return _do(asked)
    return f"{shown['title']}?\n{shown['text']}\nTo do it, type /leak {words} {_YES}"


def for_app(words: str, allow: str | None) -> dict[str, object]:
    """The app's `/leak WORDS`: a text with the next steps, a card to answer, or what is different now."""
    if not words.strip():
        return {"text": _overview(), "companies": [{"words": company.id, "title": company.name} for company in (*COMPANIES, UNKNOWN)]}
    asked = _asked(words)
    if not _needs_yes(asked):
        return {"text": _at_once(asked), "steps": _steps(asked.company)}
    card = _card(asked)
    if allow is None:
        return {"question": card}
    if allow != card["shown"]:
        raise LeakRefused("This changed meanwhile. Look again with /leak")
    return {"text": _do(asked), "steps": _steps(asked.company)}


def _steps(company: Company) -> list[dict[str, str]]:
    is_blocked = company.id in company_blocks.blocked()
    steps = [{"words": f"unblock {company.id}", "title": "Unblock"} if is_blocked else {"words": f"block {company.id}", "title": "Block now"}]
    if _removable(company):
        steps.append({"words": f"remove-key {company.id}", "title": "Remove key"})
    return steps


def run_cli(words: str, answers: TextIO, shown: TextIO) -> None:
    """`synth-code leak …`. Only a person at a terminal lets a company in again or removes a key."""
    if not words.strip():
        shown.write(f"{_overview()}\n{_HOW}\n")
        return
    asked = _asked(words)
    if not _needs_yes(asked):
        shown.write(f"{_typed(asked)}\n")
        return
    if not (answers.isatty() and shown.isatty()):
        raise LeakRefused("Do this in a terminal")
    card = _card(asked)
    shown.write(f"{card['title']}?\n{card['text']}\nType {_YES} to do it: ")
    shown.flush()
    if answers.readline().strip().lower() != _YES:
        shown.write("Not changed\n")
        return
    if _card(asked) != card:
        raise LeakRefused("This changed meanwhile. Look again with synth-code leak")
    shown.write(f"{_do(asked)}\n")
