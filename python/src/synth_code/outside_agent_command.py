"""`/box agent`: another company's agent does one task in a box of its own (SUB-1537).

The person reads the whole plan, the task and what goes in, and says yes to exactly that: a typed yes carries the card's code, and the
app's button its digest. The program is downloaded only after a yes of its own. No agent tool leads here. What the agent
changed comes back through the same steps as a box's changes, which `box_command.py` does with :class:`AgentSide`.
"""

from __future__ import annotations

import hashlib
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, TextIO

from .agent_box import count, size, stays_out
from .agent_program import AgentProgram, ProgramRefused
from .approval_marks import visible
from .home_paths import home_relative
from .key_refusal import KeyRefused
from .key_rule import KeyRule
from .key_store import KeyStore, StoreFailed, keychain
from .off_limits import own_folders
from .outside_agent import AgentPlan, PlanInvalid
from .outside_agent_host import PROGRAMS, plan_of
from .plain_file import canonical
from .share_check import Card

__all__ = ("USAGE", "AgentRefused", "AgentSide", "Place", "command", "for_app", "run_cli")

USAGE: Final = "Usage: /box agent [codex|mirror|grok-build MODEL TASK|stop|changes [PATH]|copy]"
_YES: Final = "yes"
_STEPS: Final = {"box_changes": "changes", "box_change": "change", "box_copy_back": "copy_back"}
_STATES: Final = {"working": "works in its box", "finished": "is done", "failed": "did not finish"}


class AgentRefused(ValueError):
    """The step is not done. Nothing ran outside a box in its place."""


class AgentSide:
    """The client, as the steps for a box's changes use it: they get those of the outside agent."""

    at: Final = "/box agent"

    def __init__(self, client: Any) -> None:
        self._client, self.viewer = client, client.viewer

    def send(self, op: str, **fields: object) -> dict[str, Any]:
        return self._client.send("box_agent", step=_STEPS[op], **fields)


@dataclass(frozen=True, slots=True)
class Place:
    """Where the person's keys, the downloaded programs and the person's rules are."""

    programs: Path
    store: Callable[[], KeyStore]
    home: Path
    plan: Callable[[str, str, str], AgentPlan] = plan_of

    @classmethod
    def here(cls) -> Place:
        return cls(own_folders(Path.home(), os.environ)[-1] / PROGRAMS, keychain, Path.home())


@dataclass(frozen=True, slots=True)
class _Asked:
    card: Card
    act: Callable[[bool], str]  # with True it waits for a download


class _Download:
    """The one download at a time that a window waits for while the person goes on."""

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._failed: str | None = None

    def begin(self, program: AgentProgram, folder: Path) -> str:
        self._failed = None
        self._thread = threading.Thread(target=self._run, args=(program, folder), name="agent-program", daemon=True)
        self._thread.start()
        return f"Downloading {program.megabytes} MB. Ask again when it had time"

    def look(self) -> None:
        """Raises AgentRefused while it runs, and once when it failed."""
        if self._thread is not None and self._thread.is_alive():
            raise AgentRefused("The download still runs. Ask again when it had time")
        failed, self._failed = self._failed, None
        if failed is not None:
            raise AgentRefused(failed)

    def _run(self, program: AgentProgram, folder: Path) -> None:
        try:
            program.download(folder)
        except ProgramRefused as refused:
            self._failed = str(refused)


_DOWNLOAD: Final = _Download()
_LAST: Final[dict[str, str]] = {}  # the code of the last card, and what was typed for it


def _send(client: Any, step: str, **fields: object) -> Any:
    if client.viewer is not None:
        raise AgentRefused("Only the owner's own window can do this")
    return _done(client.send("box_agent", step=step, **fields))


def _done(reply: dict[str, Any]) -> Any:
    if reply["result"] == "refused":
        cause = visible(str(reply["cause"]))
        raise AgentRefused(f"{cause[:1].upper()}{cause[1:]}")
    return reply


def _asked(typed: str, client: Any, place: Place) -> _Asked:
    """The question for `codex|mirror|grok-build MODEL TASK [image sha256:DIGEST]`: the download first, when the program is not here."""
    agent, _, rest = typed.partition(" ")
    model, _, task_raw = rest.strip().partition(" ")
    task, image_arg = task_raw.strip(), None
    if " image sha256:" in task:
        left, _, right = task.rpartition(" image ")
        if left.strip() and right.strip().startswith("sha256:"):
            task, image_arg = left.strip(), right.strip()
    if agent not in ("codex", "mirror", "grok-build") or not model or not task:
        raise AgentRefused(USAGE)
    if client.viewer is not None:
        raise AgentRefused("Only the owner's own window can do this")
    seen = _done(client.send("box_plan", folder=None, image=image_arg))
    if seen["missing"] is not None:
        raise AgentRefused(
            f"Image {image_arg} is not on this computer"
            if image_arg is not None
            else "The image for boxes is not on this computer. To download it: /box download"
        )
    try:
        plan = place.plan(agent, seen["image"], model)
    except (PlanInvalid, ProgramRefused) as refused:
        raise AgentRefused(str(refused)) from refused
    try:
        # The broker asks again at each request. Here the person reads it before they say yes.
        KeyRule.here(Path(seen["package"]), place.home).may_ask(plan.grant)
    except KeyRefused as refused:
        raise AgentRefused(f"{plan.name} cannot work in this project · {refused.detail} · /security shows its rules") from refused
    service = plan.grant.service
    try:
        if not place.store().holds(service.id):
            raise AgentRefused(f"No {service.name} key is kept for this. Add one in a terminal: synth-code command-keys add {service.id}")
    except StoreFailed as failed:
        raise AgentRefused(str(failed)) from failed
    program = plan.program
    if not program.here(place.programs):
        _DOWNLOAD.look()
        lines = (program.line, "It is checked when it arrives and before each start. It runs only in a box")
        return _Asked(_card(f"Download {plan.name}", lines, program.sha256), lambda waits: _fetch(program, place, waits=waits))
    kept = ((_send(client, "state")["agent"] or {}).get("changes") or {}).get("files")
    loses = (f"The last agent's {count(kept, 'change')} are not copied yet. This run takes their place",) if kept else ()
    lines = (*plan.lines(), *loses, f"{home_relative(Path(seen['package']))} · {count(seen['files'], 'file')} · {size(seen['bytes'])}",
             *stays_out(seen["left_out"]), "The task", *(f"  {line}" for line in task.splitlines()))

    def start(_: bool) -> str:
        fields: dict[str, object] = {
            "agent": agent, "model": model, "task": task, "plan": plan.shown(), "contents": seen["contents"],
        }
        if image_arg is not None:
            fields["image"] = image_arg
        _send(client, "start", **fields)
        return f"{plan.name} works in its box. /box agent shows how it goes"

    return _Asked(_card(f"Let {plan.name} do this task", lines, [plan.shown(), seen, task]), start)


def _card(title: str, lines: tuple[str, ...], exact: object) -> Card:
    text = "\n".join(visible(line) for line in lines)
    return Card(title, text, hashlib.sha256(canonical({"title": title, "text": text, "exact": exact})).hexdigest())


def _fetch(program: AgentProgram, place: Place, *, waits: bool) -> str:
    if not waits:
        return _DOWNLOAD.begin(program, place.programs)
    try:
        program.download(place.programs)
    except ProgramRefused as refused:
        raise AgentRefused(str(refused)) from refused
    return "Downloaded"


def _told(typed: str, client: Any) -> str | None:
    """What needs no question. None for a task."""
    if typed == "stop":
        _send(client, "stop")
        return "Stopped. What it changed until then is kept · /box agent changes"
    return _status(client) if not typed else None


def _status(client: Any) -> str:
    seen = _send(client, "state")["agent"]
    if seen is None:
        return f"No outside agent worked in this session\n{USAGE}"
    files = (seen["changes"] or {}).get("files", 0)
    lines = [f"{seen['agent'].title()} {_STATES[seen['state']]}" + (f" · {seen['fault']}" if seen["fault"] else "")]
    if seen["said"]:
        # A mark before each line: what it says can look like a card, and no line of it may stand like ours.
        lines += ["It says, from its box:", *(f"│ {line}" for line in seen["said"].splitlines())]
    if files:
        lines.append(f"{count(files, 'change')} · /box agent changes")
    return "\n".join(map(visible, lines)) + f"\n{USAGE}"


def command(rest: str, client: Any, place: Place | None = None) -> str:
    """`/box agent …`, typed by the person. A task can end in any word, so the yes stands alone with the card's code."""
    typed, place = rest.strip(), place or Place.here()
    if (told := _told(typed, client)) is not None:
        return told
    if typed.startswith(f"{_YES} "):
        code = typed.removeprefix(_YES).strip()
        if (typed := _LAST.pop(code, "")) and (asked := _asked(typed, client, place)).card.code == code:
            return asked.act(False)
        raise AgentRefused("It is not what you agreed to. Ask again")
    asked = _asked(typed, client, place)
    _LAST.clear()
    _LAST[asked.card.code] = typed
    return f"{asked.card.title}?\n{asked.card.text}\nTo do it, type /box agent {_YES} {asked.card.code}"


def for_app(typed: str, client: Any, allow: str | None, place: Place | None = None) -> dict[str, object]:
    """The app's `/box agent WORDS`: a question to answer, or a text."""
    typed = typed.strip()
    if (told := _told(typed, client)) is not None:
        return {"text": told}
    asked = _asked(typed, client, place or Place.here())
    if allow is None:
        return {"question": {"title": asked.card.title, "text": asked.card.text, "shown": asked.card.shown, "yes": asked.card.title.split(" ")[0]}}
    if allow != asked.card.shown:
        raise AgentRefused("It is not what you agreed to. Look at it again")
    return {"text": asked.act(False)}


def run_cli(typed: str, client: Any, answers: TextIO, out: TextIO, place: Place | None = None) -> None:
    """`synth-code box agent …`. Only a person at a terminal says yes."""
    typed, place = typed.strip(), place or Place.here()
    if (told := _told(typed, client)) is not None:
        out.write(f"{told}\n")
        return
    if not (answers.isatty() and out.isatty()):
        raise AgentRefused("Say yes to this from a terminal")
    while True:
        asked = _asked(typed, client, place)
        out.write(f"{asked.card.title}?\n{asked.card.text}\nType {_YES} to do it: ")
        out.flush()
        if answers.readline().strip().lower() != _YES:
            out.write("Not done\n")
            return
        now = _asked(typed, client, place)  # the answer took time
        if now.card.shown != asked.card.shown:
            raise AgentRefused("It changed while you read it. Look at it again")
        out.write(f"{now.act(True)}\n")
        if not now.card.title.startswith("Download"):
            return
