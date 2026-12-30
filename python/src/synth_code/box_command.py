"""`/box`: a session that works in a closed box, on a copy of the project folder (SUB-1536).

The runtime (`src/agent_box/session.rs`) decides what goes in and holds the box. Here are the person's own steps in every
client: read what a box would get and start it, download its image, see what the box changed, and copy that back. Each
step that does something is a question first. The person repeats it with `yes`, or presses the button of the app's
question, which sends `shown`: what was asked, and nothing that changed since. No agent tool leads here.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import Any, Final, TextIO, TypeVar

from . import box_kinds, box_workflow, box_workflow_tui, lab_package_command, outside_agent_command
from .agent_box import count, size, status_line, stays_out
from .approval_marks import visible
from .home_paths import home_relative
from .lab_package import Package, PackageRefused
from .limits import LIMITS
from .outside_agent_command import AgentRefused, AgentSide
from .plain_file import canonical
from .share_check import CODE_LETTERS, split_yes

__all__ = ("USAGE", "BoxRefused", "command", "for_app", "run_cli")

USAGE: Final = ("Usage: /box [start [FOLDER|package CODE] [image sha256:DIGEST]|changes [PATH]|copy|download|package [PROPOSAL.toml]"
                "|agent [codex|mirror|grok-build MODEL TASK]|workflows [ID]|kinds|rate KIND weak|fair|strong]")
_YES: Final = "yes"
_Said = TypeVar("_Said")
_RULES: Final = (
    "Core works on a copy of this folder. In the box there is no network, no key and no other file of this computer",
    "Commands in the box run without asking you",
    "Off in this session: web, connected tools, notebook, jobs, views, subagents and side agents",
    "What Core reads in the box still goes to its model",
    "Nothing is changed in your folder. You see the changes and decide whether they are copied",
)


class BoxRefused(ValueError):
    """The box, or a step with it, is not there. Nothing ran outside a box in its place."""


@dataclass(frozen=True, slots=True)
class _Image:
    name: str
    holds: str
    repository: str
    digest: str
    tag: str
    download_megabytes: int


@cache
def _own_image() -> _Image:
    return _Image(**json.loads(files("synth_code").joinpath("schema/box_image.json").read_text("utf-8")))


@dataclass(frozen=True, slots=True)
class _Question:
    """One step that waits for the person's yes."""

    title: str
    text: str
    shown: str
    words: str
    bound: str = ""  # what the runtime itself compares with, when it does

    @classmethod
    def of(cls, title: str, lines: Sequence[str], exact: object, words: str) -> _Question:
        return cls(title, "\n".join(visible(line) for line in lines), hashlib.sha256(canonical({"asked": exact})).hexdigest(), words)


@dataclass(frozen=True, slots=True)
class _Words:
    """What the person typed after `/box`."""

    verb: str
    folder: str | None = None
    image: str | None = None
    path: str | None = None
    approved: str | None = None  # the code of a package that the person allowed

    @classmethod
    def read(cls, typed: str) -> _Words:
        verb, _, rest = typed.strip().partition(" ")
        rest = rest.strip()
        match verb:
            case "" | "copy" | "download" if not rest:
                return cls(verb)
            case "kinds" if not rest:
                return cls(verb)
            case "rate":
                return cls(verb, path=rest)
            case "changes":
                return cls(verb, path=rest or None)
            case "start":
                if rest.startswith("package "):
                    code, _, image = rest.removeprefix("package ").strip().partition(" image ")
                    return cls(verb, approved=code.strip(), image=image.strip() or None)
                folder, _, image = f" {rest}".rpartition(" image ") if " image " in f" {rest}" else (rest, "", "")
                return cls(verb, folder=os.path.expanduser(folder.strip()) or None, image=image.strip() or None)
        raise BoxRefused(USAGE)


def _ask(client: Any, op: str, **fields: object) -> dict[str, Any]:
    if client.viewer is not None:
        raise BoxRefused("Only the owner's own window can do this")
    reply = client.send(op, **fields)
    if reply["result"] == "refused":
        raise BoxRefused(_refusal(reply))
    return reply


def _refusal(reply: Mapping[str, Any]) -> str:
    cause = visible(str(reply["cause"]))
    return f"{cause[:1].upper()}{cause[1:]}"


def _contents(client: Any, words: _Words) -> tuple[Package | None, dict[str, object]]:
    """The allowed package that WORDS name, and what the runtime gets to find what goes in."""
    if (code := words.approved) is None:
        return None, {"folder": words.folder, "image": words.image, "approved": None}
    package = _refusing(lambda: lab_package_command.allowed(client, code))
    return package, {"folder": None, "image": words.image, "approved": package.digest}


def _start(client: Any, words: _Words) -> _Question:
    package, contents = _contents(client, words)
    plan = _ask(client, "box_plan", **contents)
    if (missing := plan["missing"]) is not None:
        if missing["download_megabytes"] is None:
            raise BoxRefused(f"The image {missing['name']} is not on this computer")
        if _DOWNLOADS.running:
            raise BoxRefused(_DOWNLOADS.words)
        if (failed := _DOWNLOADS.failure()) is not None:
            raise BoxRefused(failed)
        return _download()
    kept = (client.send("owner_view").get("agent_box") or {}).get("changes") or {}
    loses = (f"The last box's {count(kept['files'], 'change')} are not copied yet. A new box takes their place",) if kept.get("files") else ()
    typed = " ".join(filter(None, ("start", words.folder, f"package {words.approved}" if words.approved else None, f"image {words.image}" if words.image else None)))
    lines = (f"{home_relative(Path(plan['package']))} · {count(plan['files'], 'file')} · {size(plan['bytes'])}", box_kinds.card_line("docker"), *loses, *stays_out(plan["left_out"]), *_goes_to(package), *_RULES)
    return _Question.of("Run this session in a box", lines, [plan, package and package.digest], typed)


def _goes_to(package: Package | None) -> list[str]:
    if package is None:
        return []
    return [f"Goes only to · {package.lab.line}", "Another model gets nothing in this session", *lab_package_command.file_lines(package),
            *lab_package_command.check_lines(package)]


def _download() -> _Question:
    image = _own_image()
    lines = (f"{image.name} · {image.holds}", f"{image.download_megabytes} MB from Docker Hub, once",
             "Docker keeps it. A box itself never downloads anything")
    return _Question.of("Download the image for boxes", lines, image.digest, "download")


class _Downloads:
    """The one download at a time that a window waits for while the person goes on."""

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._failed: str | None = None

    def begin(self) -> str:
        if not self.running:
            self._failed = None
            self._thread = threading.Thread(target=self._run, name="box-image", daemon=True)
            self._thread.start()
        return self.words

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def words(self) -> str:
        return f"Downloading {_own_image().download_megabytes} MB. Type /box start again when it had time"

    def failure(self) -> str | None:
        """Why the last one failed, once."""
        failed, self._failed = self._failed, None
        return failed

    def _run(self) -> None:
        try:
            _fetch()
        except BoxRefused as refused:
            self._failed = str(refused)


_DOWNLOADS: Final = _Downloads()


def _fetch() -> str:
    """Download the image that `schema/box_image.json` names, and nothing else. Docker checks its digest."""
    image = _own_image()
    docker = shutil.which("docker") or next((path for path in ("/opt/homebrew/bin/docker", "/usr/local/bin/docker") if Path(path).is_file()), None)
    if docker is None:
        raise BoxRefused("Docker is not installed on this computer")
    named = f"{image.repository}@{image.digest}"
    own = {name: os.environ[name] for name in ("HOME", "PATH", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG") if name in os.environ}
    # The tag keeps `docker image prune` from taking it.
    for step in (("pull", "--quiet", named), ("tag", named, image.tag)):
        try:
            done = subprocess.run([docker, *step], env=own, capture_output=True, text=True, timeout=LIMITS.box_download_seconds, check=False)
        except subprocess.TimeoutExpired as late:
            raise BoxRefused("The download took too long. Try again") from late
        if done.returncode != 0:
            raise BoxRefused(f"Not downloaded · {visible(' '.join(done.stderr.split()))[:LIMITS.box_cause_chars]}")
    return "Downloaded. Start the box with /box start"


_KINDS: Final[Mapping[str, str]] = {"added": "New", "changed": "Changed", "deleted": "Deleted"}


def _row(change: Mapping[str, Any]) -> str:
    parts = [_KINDS[change["kind"]], change["path"]]
    if change["kind"] != "deleted":
        parts.append(size(change["bytes"]))
    if change["executable"]:
        parts.append("a program")
    if change["fit"] != "ready":
        parts.append("not copied: " + (change["why"] if change["fit"] == "blocked" else "your folder has it already"))
    return " · ".join(parts)


def _side(side: Mapping[str, Any]) -> list[str] | None:
    """The lines of one side; None when it is not text that can be shown."""
    match side["content"]:
        case "none":
            return []
        case "text":
            return [visible(line) for line in side["text"].split("\n")]
    return None


def _diff(client: Any, change: Mapping[str, Any]) -> list[str]:
    sides = _ask(client, "box_change", path=change["path"])
    before, after = _side(sides["before"]), _side(sides["after"])
    if before is None or after is None:
        facts = next(sides[name] for name in ("after", "before") if sides[name]["content"] == "facts")
        return [f"Not text, or too long to show · {size(facts['bytes'])} · sha256 {facts['sha256']}"]
    return list(difflib.unified_diff(before, after, f"your folder/{change['path']}", f"box/{change['path']}", lineterm=""))


def _changes(client: Any, path: str | None) -> str:
    seen = _ask(client, "box_changes")
    if path is not None:
        change = next((change for change in seen["changes"] if change["path"] == path), None)
        if change is None:
            raise BoxRefused(f"{path} is not among the changes")
        return "\n".join((_row(change), *_diff(client, change)))
    lines = [visible(_row(change)) for change in seen["changes"]] or ["No changes"]
    return "\n".join((*lines, *(f"Not carried · {visible(row['path'])} · {row['why']}" for row in seen["refused"]),
                      f"To see one: {_at(client)} changes PATH. To copy them: {_at(client)} copy"))


def _checked(said: Mapping[str, Any]) -> list[str]:
    """What the package's check command said, and nothing about what that means."""
    if said["state"] == "none":
        return ["Nothing was checked"]
    command = shlex.join(said["command"])
    match said["state"]:
        case "running":
            return [f"NOT CHECKED YET · {command} still runs. /box copy shows what it said when it has ended"]
        case "ended":
            lines = [f"Check {'passed' if said['code'] == 0 else 'failed'} · {command} ended with {said['code']}"]
        case _:
            lines = [f"Check could not run · {command} · {said['why']}"]
    for name in ("output", "errors"):
        if said[name]:
            lines += [f"Its last {name}", *(f"  | {line}" for line in said[name].split("\n"))]
    return [*lines, "The command said this, in a new box with the files you allowed and these changes. The changes can affect what it says"]


def _copy(client: Any) -> _Question:
    """All that would be written, line by line. What does not fit on the card is named on it."""
    seen = _ask(client, "box_changes")
    ready = [change for change in seen["changes"] if change["fit"] == "ready"]
    if not ready:
        raise BoxRefused("Nothing to copy" if not seen["changes"] else _changes(client, None))
    # Only a package names a check. An outside agent's changes never get the one of the session.
    checked = {"state": "none"} if isinstance(client, AgentSide) else _ask(client, "box_check", shown=seen["shown"])
    lines = [*_checked(checked), "This came out of the box. Read it as you would read a stranger's patch"]
    lines += [_row(change) for change in seen["changes"]]
    lines += [f"Not carried · {row['path']} · {row['why']}" for row in seen["refused"]]
    unseen = []
    for change in ready:
        diff = _diff(client, change)
        if len(lines) + len(diff) > LIMITS.box_card_lines_max:
            unseen.append(change["path"])
        else:
            lines += ["", *diff]
    if unseen:
        lines += ["", *(f"NOT SHOWN HERE · {path} · read it with {_at(client)} changes {path}" for path in unseen)]
    asked = _Question.of(f"Copy {count(len(ready), 'change')} to {home_relative(Path(seen['folder']))}", lines, [seen["shown"], checked], "copy")
    return replace(asked, bound=seen["shown"])


def _refusing(step: Callable[[], _Said]) -> _Said:
    """STEP of a package, with its refusal as one of this command."""
    try:
        return step()
    except (PackageRefused, AgentRefused) as refused:
        raise BoxRefused(str(refused)) from refused


def _at(client: Any) -> str:
    """What the person types for the changes that CLIENT gives: of the session's box, or of an outside agent."""
    return client.at if isinstance(client, AgentSide) else "/box"


def _agent(typed: str) -> tuple[str, bool] | None:
    """What was typed after `/box agent`, and whether it is a step with changes, as a box has it. None for the rest."""
    verb, _, rest = typed.strip().partition(" ")
    return (rest.strip(), rest.split(" ")[0] in ("changes", "copy")) if verb == "agent" else None


def _package(typed: str) -> str | None:
    """What was typed after `/box package`; None for the rest of `/box`."""
    verb, _, rest = typed.strip().partition(" ")
    return rest if verb == "package" else None


def _workflows(typed: str) -> str | None:
    """What was typed for `/box workflows [ID]` or `/box workflow ID`; None for the rest."""
    verb, _, rest = typed.strip().partition(" ")
    return f"{verb} {rest}".strip() if verb in ("workflows", "workflow") else None


def _run_workflows(typed: str, client: Any) -> str:
    agent_reply = None
    if client.viewer is None:
        try:
            agent_reply = client.send("box_agent", step="state")
        except (ValueError, RuntimeError, OSError):
            agent_reply = None
    live = box_workflow.from_runtime_state(agent_reply, None, run_id=getattr(client, "run", ""))
    ledger = box_workflow.BoxWorkflowLedger(Path(client.state)) if getattr(client, "state", None) else None
    runs = (
        ledger.merge(live)
        if (ledger is not None and live and client.viewer is None)
        else (ledger.load() if (ledger is not None and ledger.path.is_file()) else live)
    )
    try:
        return box_workflow_tui.handle_workflows_subcommand(typed, runs)
    except ValueError as err:
        raise BoxRefused(str(err)) from err


def _apply(client: Any, words: _Words, question: _Question, *, waits: bool = False) -> str:
    """Do what QUESTION asked. A window does not wait for a download."""
    if question.words == "download":
        return _fetch() if waits else _DOWNLOADS.begin()
    if question.words == "copy":
        done = _ask(client, "box_copy_back", shown=question.bound)
        lines = [f"Copied {count(len(done['paths']), 'change')} to {home_relative(Path(done['folder']))}"]
        if done["stopped"]:
            lines.append(f"Stopped there · {visible(done['stopped'])}")
        if done["left"]:
            lines.append(f"{count(done['left'], 'change')} not copied · {_at(client)} changes")
        return "\n".join(lines)
    _ask(client, "box_start", **_contents(client, words)[1])
    return "This session runs in a box now\nWrite to Core as always. /box shows what it changed"


def _told(client: Any, words: _Words) -> str | None:
    """The answer to words that are no question."""
    match words.verb:
        case "":
            return _status(client)
        case "changes":
            return _changes(client, words.path)
        case "kinds" | "rate":
            if client.viewer is not None:
                raise BoxRefused("Only the owner's own window can do this")
            try:
                if words.verb == "kinds":
                    return box_kinds.listing()
                kind, _, security = (words.path or "").partition(" ")
                return box_kinds.rate(kind, security.strip())
            except box_kinds.RatingRefused as refused:
                raise BoxRefused(str(refused)) from refused
    return None


def _question(client: Any, words: _Words) -> _Question:
    match words.verb:
        case "start":
            return _start(client, words)
        case "copy":
            return _copy(client)
    return _download()


def _status(client: Any) -> str:
    line = status_line(client.send("owner_view"))
    if line is None:
        return "This session does not run in a box. In a new session, /box start shows what a box would get"
    return f"{line}\n{USAGE}"


def command(rest: str, client: Any) -> str:
    """`/box …`, typed by the person."""
    if (workflows := _workflows(rest)) is not None:
        return _run_workflows(workflows, client)
    if (package := _package(rest)) is not None:
        return _refusing(lambda: lab_package_command.command(package, client))
    if (agent := _agent(rest)) is not None:
        words, changes = agent
        return command(words, AgentSide(client)) if changes else _refusing(lambda: outside_agent_command.command(words, client))
    typed, code = split_yes(rest)
    agreed = code is not None or typed.endswith(f" {_YES}")
    words = _Words.read(typed.removesuffix(f" {_YES}") if agreed else typed)
    if (told := _told(client, words)) is not None:
        return told
    question = _question(client, words)
    # A copy takes the code of the card: Core or the check can have gone on since the person read it.
    exact = f" {question.shown[:CODE_LETTERS]}" if question.words == "copy" else ""
    if agreed and question.words.split(" ")[0] == words.verb and exact.strip() == (code or ""):
        return _apply(client, words, question)
    return f"{question.title}?\n{question.text}\nTo do it, type {_at(client)} {question.words} {_YES}{exact}"


def for_app(typed: str, client: Any, allow: str | None) -> dict[str, object]:
    """The app's `/box WORDS`: a question to answer, or what is different now."""
    if (workflows := _workflows(typed)) is not None:
        return {"text": _run_workflows(workflows, client)}
    if (package := _package(typed)) is not None:
        return lab_package_command.for_app(package, client, allow)
    if (agent := _agent(typed)) is not None:
        rest, changes = agent
        if changes:
            return for_app(rest, AgentSide(client), allow)
        return _refusing(lambda: outside_agent_command.for_app(rest, client, allow))
    words = _Words.read(typed)
    if (told := _told(client, words)) is not None:
        return {"text": told, "patch": words.verb == "changes" and words.path is not None}
    question = _question(client, words)
    if allow is None:
        return {"question": {"title": question.title, "text": question.text, "shown": question.shown, "yes": question.title.split(" ")[0],
                             "patch": question.words == "copy"}}
    if allow != question.shown:
        raise BoxRefused("Something changed meanwhile. Look again with /box")
    return {"text": _apply(client, words, question)}


def run_cli(words: Sequence[str], client: Any, answers: TextIO, out: TextIO) -> bool:
    """`synth-code box …`. Only a person at a terminal says yes. Whether the session has a new box now."""
    if (workflows := _workflows(" ".join(words))) is not None:
        out.write(f"{_run_workflows(workflows, client)}\n")
        return False
    if (package := _package(" ".join(words))) is not None:
        _refusing(lambda: lab_package_command.run_cli(package, client, answers, out))
        return False
    if (agent := _agent(" ".join(words))) is not None:
        typed, changes = agent
        if changes:
            return run_cli(typed.split(" "), AgentSide(client), answers, out)
        _refusing(lambda: outside_agent_command.run_cli(typed, client, answers, out))
        return False
    asked = _Words.read(" ".join(words))
    if (told := _told(client, asked)) is not None:
        out.write(f"{told}\n")
        return False
    question = _question(client, asked)
    if not (answers.isatty() and out.isatty()):
        raise BoxRefused("Say yes to this from a terminal")
    out.write(f"{question.title}?\n{question.text}\nType {_YES} to do it: ")
    out.flush()
    if answers.readline().strip().lower() != _YES:
        out.write("Not done\n")
        return False
    out.write(f"{_apply(client, asked, question, waits=True)}\n")
    if asked.verb == "start" and question.words == "download":
        return run_cli(words, client, answers, out)  # the image is here now, so this asks about the box itself
    return asked.verb == "start"
