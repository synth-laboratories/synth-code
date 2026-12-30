"""Operations shared by the installed terminal and headless clients."""

from __future__ import annotations

import difflib
import json
import shlex
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from . import approvals, share_check
from .approval_marks import visible
from .client import bound_workspace
from .edition import Feature, require_feature
from .labels import code_label
from .session import edit, message, revise
from .terminal_output import json_text


def preview(client, identity):
    return format_preview(client.send("preview", effect=identity))


def _lines(text: str) -> list[str]:
    """Lines by newline only: a carriage return stays inside its line, where it is marked."""
    return text.removesuffix("\n").split("\n")


def format_preview(data):
    before = data["before_content"]
    if before is None:
        return "\n".join((visible(f"{data['name']} · {data['digest']}"), *map(visible, data["content"].split("\n"))))
    diff = difflib.unified_diff(
        _lines(before),
        _lines(data["content"]),
        fromfile=data["name"] + " (before)",
        tofile=data["name"] + " (proposed)",
        lineterm="",
    )
    return "\n".join((visible(f"{code_label(data['phase'])} · {data['digest']}"), *map(visible, diff)))


def _command_log(client, arguments: str) -> str:
    if client.viewer is not None:
        raise ValueError("Command logs are available to the run owner")
    words = arguments.split()
    if not words:
        raise ValueError("Usage: /command-log JOB [stdout|stderr] [OFFSET]")
    job, *parameters = words
    stream = parameters.pop(0) if parameters and parameters[0] in {"stdout", "stderr"} else None
    if len(parameters) > 1 or parameters and not (parameters[0].isascii() and parameters[0].isdecimal()):
        raise ValueError("Usage: /command-log JOB [stdout|stderr] [OFFSET]")
    offset = int(parameters[0]) if parameters else 0
    page = client.send("command_log", job=job, stream=stream, offset=offset)
    if page["text"] is None:
        return "Command log unavailable"
    label = f"Command {page['stream']} · {page['offset']} / {page['bytes']} B"
    if page["next_offset"] is not None:
        label += f" · Next {page['next_offset']}"
    return f"{label}\n{page['text']}"


def _shared(project: Path, command: str, code: str | None, share: Callable[[share_check.Consent], dict]) -> dict | str:
    """What SHARE made, or the card with the words that agree to exactly that one."""
    try:
        return share(share_check.typed(project, code))
    except share_check.ShareRefused as refused:
        if refused.card is None:
            raise
        first = [] if refused.code is share_check.ShareCode.NOT_AGREED else [str(refused)]
        return "\n".join((*first, refused.card.title, f"To send it, type {command} yes {refused.card.code}", refused.card.text))


def operator(client, workspace, command, identity=None):
    identity = identity or uuid4().hex
    verb, _, rest = command.partition(" ")
    rest = rest.strip()
    if verb == "study":
        research = require_feature(Feature.RESEARCH)
        args = shlex.split(rest)
        if len(args) not in (2, 3) or args[1] not in ("seed", "propose", "grade"):
            raise ValueError("Expected study specification, stage and optional round")
        return research.study(
            client, Path(args[0]), args[1], int(args[2]) if len(args) > 2 else 1
        )
    if verb == "panel":
        return require_feature(Feature.HOSTED_ARTIFACTS).panel_view(client, int(rest))
    if verb in ("resume", "composition"):
        return client.send(verb)
    if verb == "checkpoint":
        through, _, summary = rest.partition(" ")
        return client.send(
            "checkpoint", id=identity, through=int(through), summary=summary
        )
    if verb == "ask":
        role, _, text = rest.partition(" ")
        return message(client, role, text, identity)
    if verb in ("edit", "create"):
        words = shlex.split(rest)
        if len(words) < 2:
            raise ValueError("Expected file and edit request")
        return edit(
            client, identity, words[0], " ".join(words[1:]), create=verb == "create"
        )
    if verb == "review":
        return preview(client, rest)
    if verb == "command-log":
        return _command_log(client, rest)
    if verb in ("approve", "deny", "later"):
        # Every form resolves through the pending queue and re-checks the digest the owner saw;
        # the policy effect is `/approve policy DIGEST` like any other.
        effect, digest = approvals.resolve_target(client, rest.split(), verb)
        if verb == "deny":
            return approvals.deny(client, effect, digest)
        if verb == "later":
            return approvals.put_off(client, effect, digest)
        return approvals.approve(client, effect, digest, pending=approvals.waiting(client, effect))
    if verb == "steer":
        turn, _, text = rest.partition(" ")
        return client.send("steer", id=turn, operation=identity, message=text)
    if verb == "cancel":
        return client.send("cancel", id=rest)
    if verb == "skills":
        from .skills import action

        args = shlex.split(rest)
        if len(args) > 2:
            raise ValueError("Expected skill action and name")
        out = action(
            client,
            args[0] if args else "list",
            args[1] if len(args) == 2 else None,
            workspace,
            identity,
        )
        return out if isinstance(out, str) else json_text(out, indent=2)
    if verb == "note":
        fields = shlex.split(rest)
        if len(fields) < 5:
            raise ValueError(
                "Expected kind, scope, document ID, previous revision and text"
            )
        kind, scope, key, expected = fields[:4]
        return revise(
            client, kind, scope, key, int(expected), " ".join(fields[4:]), identity
        )
    if verb == "profile":
        return client.send("configure", profile=json.loads(Path(rest).read_text()))
    if verb == "status":
        return client.send("snapshot")
    if verb in ("publish", "pin"):
        artifacts = require_feature(Feature.HOSTED_ARTIFACTS)
        project = Path(workspace) if workspace else bound_workspace(client)
    if verb == "publish":
        words, code = share_check.split_yes(rest)
        notebook, cursor = words.split()
        return _shared(project, f"/publish {words}", code, lambda consent: artifacts.publish(client, notebook, int(cursor), consent))
    if verb == "pin":
        words, code = share_check.split_yes(rest)
        fields = words.split()
        if len(fields) not in (4, 5):
            raise ValueError("Expected notebook, panel ID, cursor, trial seq and optional trial SHA-256")
        from .panel_pin import pin_panel

        notebook, panel_id, cursor, trial, *trial_sha256 = fields
        return _shared(project, f"/pin {words}", code, lambda consent: pin_panel(
            client, notebook, panel_id, int(cursor), int(trial), *trial_sha256, consent=consent))
    raise ValueError("Unknown command")
