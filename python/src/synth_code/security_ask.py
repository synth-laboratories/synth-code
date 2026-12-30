"""One change of a project's security rules that Core asked for in chat, worked out and made here (SUB-1523).

The runtime (``src/security_change.rs``) decides who may ask and who may answer, and runs this as a process of its own.
Without ``shown`` a change that lets nobody new in is made at once, and one that lets more in only comes back as a card.
With ``shown`` the person has answered a card: the change is made if that card is still exactly this change of these rules.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Final

from . import security_command
from .model_access import ModelAccessRefused, Route
from .project_rules import RulesUnreadable
from .route_trust import COMPANIES, Training
from .security_command import Change, Preset, SecurityRefused

__all__ = ("Kind", "answer", "main")

RULES_CHANGED: Final = "security_rules_changed"
_NOT_POSSIBLE: Final = "security_change_not_possible"
_UNREADABLE: Final = "security_rules_unreadable"


class Kind(StrEnum):
    """What an agent may ask to change (`Kind`, `src/security_change.rs`)."""

    STOP_COMPANY = "stop_company"
    USE_COMPANY = "use_company"
    PRESET = "preset"
    LABEL_FILE = "label_file"


def _words(kind: Kind, name: str) -> str:
    """The change as a person types it after `/security`. NAME cannot turn one kind into another."""
    match kind:
        case Kind.STOP_COMPANY | Kind.USE_COMPANY:
            wanted = name.strip().casefold().replace(" ", "-")
            company = next((company for company in COMPANIES
                            if wanted in (company.id, company.name.casefold().replace(" ", "-"))), None)
            if company is None:
                raise SecurityRefused(f"Unknown company · {name} · one of {', '.join(company.name for company in COMPANIES)}")
            return f"{'stop' if kind is Kind.STOP_COMPANY else 'use'} {company.id}"
        case Kind.PRESET:
            wanted = name.strip().casefold().replace(" ", "-")
            if wanted not in {preset.word for preset in Preset}:
                raise SecurityRefused(f"Unknown preset · {name} · one of {', '.join(preset.word for preset in Preset)}")
            return wanted
        case Kind.LABEL_FILE:  # The path and the label. `plan` takes the last word as the label and the rest as one path.
            return f"label {name.strip()}"


def _trains(change: Change) -> list[str]:
    """The company of a change that is known to train on what it gets: the yes to that is this card's own."""
    if change.company is None or change.company.training is not Training.KNOWN:
        return []
    return [f"{change.company.name} is known to train on what it gets"]


def answer(request: Mapping[str, object]) -> dict[str, object]:
    """The reply to one request of the runtime. Raises SecurityRefused, RulesUnreadable or ModelAccessRefused."""
    project = Path(str(request["workspace"]))
    routes = tuple(dict.fromkeys(Route(row["provider"], row["model"]) for row in request["routes"]))
    words = _words(Kind(request["kind"]), str(request["name"]))
    change = security_command.plan(words, project)
    if change is None:
        return {"result": "nothing", "text": "Nothing changes"}
    if change.file is not None:  # One form for each way to write the path: a change that was declined stays declined.
        words = f"label {change.file.relative_to(change.before.own.project)} {words.rsplit(' ', 1)[1]}"
    if change.looser:
        card = security_command.card(change, project, routes)
        if request["shown"] is None:
            text = "\n".join((*_trains(change), card["text"]))
            return {"result": "card", "words": words, "title": card["title"], "text": text, "shown": card["shown"]}
        if request["shown"] != card["shown"]:
            return _refused(RULES_CHANGED, "The rules changed after the card was shown")
    elif request["shown"] is not None:
        return _refused(RULES_CHANGED, "The rules changed after the card was shown")
    return {"result": "applied", "text": security_command.apply(change, project, routes)}


def _refused(code: str, cause: str) -> dict[str, object]:
    return {"result": "refused", "code": code, "stage": "security_change", "cause": cause}


def main() -> None:
    try:
        reply = answer(json.load(sys.stdin))
    except SecurityRefused as refused:
        reply = _refused(_NOT_POSSIBLE, str(refused))
    except (RulesUnreadable, ModelAccessRefused) as refused:
        reply = _refused(_UNREADABLE, str(refused))
    json.dump(reply, sys.stdout)


if __name__ == "__main__":
    main()
