"""`/auto-approve`: let a reviewer model look at what waits for the person's yes, let its yes run low-risk actions until a
time, or stop it; and the report of what ran (SUB-1539).

Stopping, and going back to advice, apply at once. Turning it on, up, or to another reviewer first shows what that does, and happens only after a yes to
exactly that: the person repeats it with `yes` and the code of the card, or presses the button of the app's card, which sends `shown`. No tool
of an agent and no MCP client reaches this.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from datetime import datetime, time
from importlib.util import find_spec
from pathlib import Path
from typing import Final, TextIO, TypeAlias

from . import auto_approve_report, model_access
from .approval_marks import visible
from .auto_approve_policy import FILE_NAME
from .auto_approve_settings import (
    OFF,
    LabModel,
    LabProvider,
    LocalModel,
    Mode,
    Reviewer,
    Setting,
    keep,
    next_time,
    setting_of,
)
from .edition import BUILD_EDITION, auto_approve_available
from .loopback_url import LocalRuntimeError, validate_loopback_url
from .plain_file import canonical
from .project_rules import rules_of
from .share_check import CODE_LETTERS, split_yes

__all__ = ("USAGE", "AutoApproveRefused", "command", "for_app", "needs_runtime", "reviewer_of", "run_cli")

USAGE: Final = ("Usage: /auto-approve [off|advice REVIEWER|low [until HH:MM] REVIEWER|report] · REVIEWER is codex MODEL, inkling MODEL, "
                "local [MODEL] or local http://127.0.0.1:PORT/v1 MODEL")
_YES: Final = "yes"
# What asks a reviewer; an edition without the notebook's models does not have it.
_REVIEW: Final = "synth_code.auto_approve_review"
_DECIDES_NOTHING: Final = "Its advice stands on the card. It decides nothing: each card still waits for you"
_RUNS_LOW: Final = "An action runs without you only when it calls it low risk and allows it. Everything else waits for you"
_STOPS: Final = "Three denials in a row, or one failed answer, end it for that turn"
_KEPT: Final = "Each action that it let run is in /auto-approve report. Edits stay as ordinary changes in the project"
_REPORT: Final = "report"
# When nobody says until when: the next morning.
_MORNING: Final = time(9)
_LIMITS: Final = ("It can be wrong in both directions. It looks only at file changes and commands inside the project with the network "
                  "off. Everything else waits for you without advice")


class AutoApproveRefused(ValueError):
    """The words are not a setting that can be made."""


Send: TypeAlias = Callable[..., Mapping[str, object]]


def needs_runtime(words: str) -> bool:
    """Whether WORDS read what the runtime of the project knows."""
    return words.split()[:1] in ([_REPORT], [Mode.LOW.value])


def _looks_like_url(word: str) -> bool:
    return "://" in word or word.lower().startswith(("http:", "https:"))


def _local_model(url: str, model: str) -> LocalModel:
    try:
        return LocalModel(validate_loopback_url(url).base_url, model)
    except LocalRuntimeError as error:
        raise AutoApproveRefused(f"Not a server on this Mac · {visible(url)}") from error
    except ValueError as error:
        raise AutoApproveRefused(str(error)) from error


def reviewer_of(words: list[str]) -> Reviewer:
    """The reviewer that WORDS name. Raises AutoApproveRefused."""
    match words:
        case [("codex" | "inkling") as provider, model]:
            return LabModel(LabProvider(provider), model)
        case ["local" | "on-device"]:
            from . import on_device

            return _local_model(on_device.ORIGIN, on_device.MODELS[0])
        case ["local", model] if not _looks_like_url(model):
            from . import on_device

            return _local_model(on_device.ORIGIN, model)
        case ["local", url, model]:
            return _local_model(url, model)
    raise AutoApproveRefused(USAGE)


def _asked(words: str, project: Path) -> Setting:
    """The setting that WORDS ask for. Raises AutoApproveRefused."""
    match words.split():
        case ["off"]:
            return OFF
        case ["advice"] if (now := setting_of(project)).reviewer is not None:
            return Setting(Mode.ADVICE, now.reviewer)
        case ["low", "until", clock, *reviewer]:
            return _low(_clock(clock), reviewer, project)
        case ["low", *reviewer]:
            return _low(_MORNING, reviewer, project)
        case ["advice", *reviewer] if reviewer:
            setting = Setting(Mode.ADVICE, reviewer_of(reviewer))
            _allowed(setting.reviewer, project)
            return setting
    raise AutoApproveRefused(USAGE)


def _clock(word: str) -> time:
    try:
        if len(word) != len("HH:MM"):
            raise ValueError("clock")
        return time.fromisoformat(word)
    except ValueError as error:
        raise AutoApproveRefused(USAGE) from error


def _low(clock: time, words: list[str], project: Path) -> Setting:
    if not auto_approve_available(BUILD_EDITION):
        raise AutoApproveRefused("This Synth Code edition has only the advice: /auto-approve advice REVIEWER")
    reviewer = reviewer_of(words) if words else setting_of(project).reviewer
    if reviewer is None:
        raise AutoApproveRefused(USAGE)
    _allowed(reviewer, project)
    return Setting(Mode.LOW, reviewer, next_time(clock))


def _allowed(reviewer: Reviewer, project: Path) -> None:
    """Refuse a reviewer that this build cannot ask, or that may not get this project's text. Each request is checked again."""
    if find_spec(_REVIEW) is None:
        raise AutoApproveRefused("This Synth Code edition has no reviewer models")
    if not isinstance(reviewer, LabModel):
        return
    route = reviewer.route
    if model_access.access(project, route, rules_of(project)) is not model_access.Access.OPEN:
        raise AutoApproveRefused(f"This model may not get this project's text · {route.line} · /security")


def _gets(reviewer: Reviewer) -> str:
    if isinstance(reviewer, LocalModel):
        return f"The server at {reviewer.url} gets them. Synth Code cannot see whether that server sends them on"
    return f"{reviewer.route.line} gets them"


def _approvals(send: Send) -> str:
    """The person's own approvals come first and stay as they are."""
    standing = auto_approve_report.report(send).approvals
    match standing:
        case 0:
            return "No approval that you gave runs actions without it now"
        case 1:
            return "1 approval that you gave runs actions without asking it"
        case _:
            return f"{standing} approvals that you gave run actions without asking it"


def _card(setting: Setting, project: Path, send: Send) -> dict[str, str]:
    """What the person reads before a yes. `shown` names exactly this change of exactly the present setting."""
    now, name = setting_of(project), project.resolve().name
    reads = "It reads your messages of the session, the exact action and the names of changed files, for each card that waits"
    if setting.until is None:
        title = f"Auto-approve advice for {name}"
        lines = (reads, _gets(setting.reviewer), _DECIDES_NOTHING, _LIMITS)
    else:
        title = f"Auto-approve low-risk actions in {name} until {_day(setting.until)}"
        lines = (f"Ends by itself {_day(setting.until)}, then only advice · another time within a day: until HH:MM",
                 _RUNS_LOW, _approvals(send), _STOPS, _KEPT, reads, _gets(setting.reviewer), _LIMITS)
    text = "\n".join((f"Reviewer · {visible(setting.reviewer.label)}", *lines))
    exact = {"title": title, "text": text, "project": str(project.resolve()), "now": _words(now)}
    return {"title": title, "text": text, "shown": hashlib.sha256(canonical(exact)).hexdigest()}


def _day(at: datetime) -> str:
    return f"{at.astimezone():%a %d %b %H:%M}"


def _words(setting: Setting) -> str:
    until = "" if setting.until is None else f" until {_day(setting.until)}"
    return setting.mode.value if setting.reviewer is None else f"{setting.mode}{until} · {visible(setting.reviewer.label)}"


def _listing(project: Path) -> str:
    setting = setting_of(project)
    says = {Mode.OFF: (), Mode.ADVICE: (_DECIDES_NOTHING, _LIMITS), Mode.LOW: (_RUNS_LOW, _STOPS, _LIMITS)}[setting.mode]
    return "\n".join((f"Auto-approve · {_words(setting)}", *(f"  {line}" for line in says),
                      f"  Policy · {FILE_NAME} in Synth Code's settings folder, or the built-in one", USAGE))


def _do(setting: Setting, project: Path) -> str:
    keep(project, setting)
    if setting.mode is not Mode.OFF and isinstance(setting.reviewer, LocalModel):
        from . import on_device

        if setting.reviewer.url == on_device.ORIGIN:
            on_device.ensure_engine_started()
    return f"Auto-approve · {_words(setting)}"


def _told(words: str, project: Path, send: Send) -> str | None:
    """The answer to WORDS that change nothing."""
    if not words:
        return _listing(project)
    return auto_approve_report.words(auto_approve_report.report(send)) if words == _REPORT else None


def _asks(setting: Setting, project: Path) -> bool:
    """Whether SETTING gives a model more than it has now, so that it needs the person's yes."""
    now = setting_of(project)
    return setting.mode is Mode.LOW or setting.mode is Mode.ADVICE and setting.reviewer != now.reviewer


def _changes(setting: Setting, project: Path) -> bool:
    return setting != setting_of(project)


def command(rest: str, project: Path, send: Send) -> str:
    """`/auto-approve …`, typed by the person."""
    words, code = split_yes(rest)
    if (told := _told(words, project, send)) is not None:
        return told
    # A yes without the code shows the card: only the code says which card the person read.
    bare = words.removesuffix(f" {_YES}")
    setting = _asked(bare, project)
    if not _changes(setting, project):
        return "Nothing changes"
    if not _asks(setting, project):
        return _do(setting, project)
    card = _card(setting, project, send)
    exact = card["shown"][:CODE_LETTERS]
    if code == exact:
        return _do(setting, project)
    return f"{card['title']}?\n{card['text']}\nTo allow it, type /auto-approve {bare} {_YES} {exact}"


def for_app(words: str, project: Path, allow: str | None, send: Send) -> dict[str, object]:
    """The app's `/auto-approve WORDS`: the state, a card to answer, or what is different now."""
    if (told := _told(words.strip(), project, send)) is not None:
        return {"text": told}
    setting = _asked(words, project)
    if not _changes(setting, project):
        return {"text": "Nothing changes"}
    if _asks(setting, project):
        card = _card(setting, project, send)
        if allow is None:
            return {"question": card}
        if allow != card["shown"]:
            raise AutoApproveRefused("This changed meanwhile. Look again with /auto-approve")
    return {"text": _do(setting, project)}


def run_cli(words: str, project: Path, answers: TextIO, shown: TextIO, send: Send) -> None:
    """`synth-code auto-approve …`. Only a person at a terminal turns it on."""
    if (told := _told(words.strip(), project, send)) is not None:
        shown.write(f"{told}\n")
        return
    setting = _asked(words, project)
    if not _changes(setting, project):
        shown.write("Nothing changes\n")
        return
    if _asks(setting, project):
        if not (answers.isatty() and shown.isatty()):
            raise AutoApproveRefused("Do this in a terminal")
        card = _card(setting, project, send)
        shown.write(f"{card['title']}?\n{card['text']}\nType {_YES} to allow it: ")
        shown.flush()
        if answers.readline().strip().lower() != _YES:
            shown.write("Not changed\n")
            return
        if _card(setting, project, send) != card:
            raise AutoApproveRefused("This changed meanwhile. Look again with synth-code auto-approve")
    shown.write(f"{_do(setting, project)}\n")
