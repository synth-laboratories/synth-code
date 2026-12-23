"""``synth-code rex hooks …``: list, make, switch, try and follow the person's own hooks."""
from __future__ import annotations

import shutil
import textwrap
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Final

from . import rex_hook_follow, rex_hook_watch, rex_hooks
from .approval_marks import local_clock
from .labels import capital, event_words, refusal_words
from .rex_actions import RexActionRefused
from .rex_hook_watch import Outcome
from .rex_scope import Place

__all__ = ["USAGE", "command", "text"]

USAGE = "rex hooks [add NAME EVENT ACTION | remove NAME | on NAME | off [NAME] | try NAME [KIND] | runs [NAME] | watch]"

_LABEL_CELLS = 9
_OUTCOMES: Final[Mapping[Outcome, str]] = MappingProxyType({
    Outcome.STARTED: "Not finished",
    Outcome.DONE: "Done",
    Outcome.REFUSED: "Refused",
    Outcome.IN_DOUBT: "Outcome unknown, may have run",
    Outcome.SKIPPED: "Skipped",
})
_STATUSES: Final[Mapping[rex_hooks.HookStatus, str]] = MappingProxyType({
    rex_hooks.HookStatus.OFF: "Off",
    rex_hooks.HookStatus.ON: "On",
    rex_hooks.HookStatus.CHANGED: "Off · Edited",
})
# The refusals of `add` that the list of actions answers. An unknown event lists the events itself.
_WRONG_ACTION: Final = frozenset({"unknown_action", "action_not_for_hooks", "person_required"})


class _AddRefused(RexActionRefused):
    """A refused `add` a list of names answers. Only the words carry the list; the JSON form is the refusal's own."""

    def __init__(self, refused: RexActionRefused, names: Sequence[str]) -> None:
        super().__init__(refused.code, refused.stage, str(refused), cause=refused.cause, choice=refused.choice)
        self._names = names

    def __str__(self) -> str:
        return "\n".join([super().__str__(), *self._names])

    def payload(self) -> dict[str, object]:
        return super().payload() | {"detail": super().__str__()}


def _add_refused(refused: RexActionRefused) -> RexActionRefused:
    """The names come from the product, never from a file: a damaged one must not hide what was typed wrong."""
    actions = _names("Actions", rex_hooks.allowed_actions())
    return _AddRefused(refused, [actions] if refused.code in _WRONG_ACTION else [_names("Events", rex_hooks.HookEvent), actions])


def _names(label: str, names: Iterable[str]) -> str:
    """One row of names. It goes on below between two names, never inside one: a person copies them."""
    return textwrap.fill(
        "  ".join(names), width=shutil.get_terminal_size().columns, initial_indent=label.ljust(_LABEL_CELLS),
        subsequent_indent=" " * _LABEL_CELLS, break_long_words=False, break_on_hyphens=False)


def _clock(at: float) -> str:
    return local_clock(datetime.fromtimestamp(at, UTC).isoformat())


def _ended(run: Mapping[str, object]) -> str:
    """`Skipped · rate limit`: how one run went, and why when it has a reason."""
    why = run["detail"] or (refusal_words(run["code"]) if run["code"] else "")
    return " · ".join(filter(None, (_OUTCOMES[Outcome(run["outcome"])], why)))


def text(body: Mapping[str, object]) -> str:
    """One row for each hook. Below it, only what went wrong."""
    lines, blocked = [], body["blocked"]
    for row in body["hooks"]:
        last = row["last_run"]
        how = "Not run yet" if last is None else f"Last run {_clock(last['at'])} · {_ended(last)}"
        status = rex_hooks.HookStatus(row["status"])
        lines.append(f"{row['name']} · {_STATUSES[status]} · {row['on']} → {row['action']} · {how}")
        if (error := row["last_error"]) is not None and error is not last:
            lines.append(f"  Last error {_clock(error['at'])} · {_ended(error)}")
        if blocked is not None and status is rex_hooks.HookStatus.ON:
            lines.append(f"  Cannot run · {blocked['detail']}")
    return "\n".join(lines) or "No hooks"


def _runs_text(rows: Sequence[Mapping[str, object]]) -> str:
    return "\n".join(" · ".join(filter(None, (
        _clock(row["at"]), row["hook"], capital(event_words(row["event"])), _ended(row)))) for row in rows) or "No runs"


def command(words: Sequence[str], values: Mapping[str, object], place: Callable[[], Place],
            config: Path) -> tuple[object, Callable[[], str] | None]:
    """One ``rex hooks`` command: its JSON, and its text where it has one."""
    match list(words):
        case []:
            blocked = rex_hook_follow.blocked()
            body = rex_hook_watch.listing() | {"blocked": None if blocked is None else blocked.to_json()}
            return body, lambda: text(body)
        case ["add", name, event, action]:
            try:
                state = rex_hooks.add(name, event, action, values)
            except RexActionRefused as refused:
                if refused.code not in _WRONG_ACTION:
                    raise
                raise _add_refused(refused) from refused
        case ["add", *_]:
            raise _add_refused(RexActionRefused("invalid_usage", "arguments", USAGE))
        case ["on", name]:
            state = rex_hooks.turn_on(name)
        case ["off"]:
            rex_hooks.turn_off()
            return {"hooks": "off"}, None
        case ["off", name]:
            rex_hooks.turn_off(name)
            return {"hook": name, "status": rex_hooks.HookStatus.OFF.value}, None
        case ["remove", name]:
            rex_hooks.remove(name)
            return {"hook": name, "status": "removed"}, None
        case ["try", name]:
            return rex_hook_watch.try_hook(name, place()), None
        case ["try", name, kind]:
            return rex_hook_watch.try_hook(name, place(), kind), None
        case ["runs"]:
            rows = rex_hook_watch.runs()
            return {"runs": rows}, lambda: _runs_text(rows)
        case ["runs", name]:
            rows = rex_hook_watch.runs(name)
            return {"runs": rows}, lambda: _runs_text(rows)
        case ["watch"]:
            rex_hook_follow.watch(place(), config)
            return {"watch": "stopped"}, None
        case _:
            raise RexActionRefused("invalid_usage", "arguments", USAGE)
    return {"hook": state.hook.to_json(), "status": state.status.value, "sha256": state.sha256}, None

