"""Operations shared by the installed terminal and headless clients."""

from __future__ import annotations

import difflib
import json
import shlex
from pathlib import Path
from uuid import uuid4

from . import approvals
from .edition import Feature, require_feature
from .session import edit, message, revise
from .skills import action


def preview(client, identity):
    return format_preview(client.send("preview", effect=identity))


def format_preview(data):
    before = data["before_content"]
    if before is None:
        return f"{data['name']} · {data['digest']}\n" + data["content"]
    diff = difflib.unified_diff(
        before.splitlines(),
        data["content"].splitlines(),
        fromfile=data["name"] + " (before)",
        tofile=data["name"] + " (proposed)",
        lineterm="",
    )
    return f"{data['phase']} · {data['digest']}\n" + "\n".join(diff)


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
    if verb in ("approve", "deny"):
        words = rest.split()
        if len(words) > 2:
            raise ValueError("Expected effect and digest")
        if len(words) == 1:
            result = client.send(verb, effect="policy", digest=words[0])
            return client.send("execute", effect="policy") if verb == "approve" else result
        effect, digest = approvals.resolve_target(client, words)
        decide = approvals.approve if verb == "approve" else approvals.deny
        return decide(client, effect, digest)
    if verb == "steer":
        turn, _, text = rest.partition(" ")
        return client.send("steer", id=turn, operation=identity, message=text)
    if verb == "cancel":
        return client.send("cancel", id=rest)
    if verb == "skills":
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
        return (
            out
            if isinstance(out, str)
            else json.dumps(out, indent=2, ensure_ascii=False)
        )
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
    if verb == "publish":
        notebook, cursor = rest.split()
        return require_feature(Feature.HOSTED_ARTIFACTS).publish(client, notebook, int(cursor))
    raise ValueError("Unknown command")
