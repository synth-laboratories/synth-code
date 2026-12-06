"""Handle command results and run navigation for the interactive terminal."""

from uuid import uuid4

from . import slash
from .operator import preview
from .session import starter


def command_result(client, pending, command):
    """Return the overlay and status produced by a completed background command."""
    try:
        value = pending.result()
        name = command.split(maxsplit=1)[0] if command else ""
        if isinstance(value, dict):
            if name == "/composition":
                value = slash.composition_result(value)
            elif name == "/study" and "effect" not in value:
                value = slash.study_result(value)
        if isinstance(value, str):
            return value, ""
        if isinstance(value, dict) and value.get("effect") and value.get("digest"):
            return preview(client, value["effect"]), f"Approval {value['effect']} {value['digest']}"
        return None, "" if isinstance(value, dict) else str(value)
    except Exception as error:  # A background provider failure must leave the composer usable.
        return None, str(error)


def switch_run(command, client, client_type):
    requested = command.rest or ("run-" + uuid4().hex[:12])
    names = slash.run_names(client)
    if command.name == "resume" and requested not in names:
        raise ValueError("Unknown run")
    if command.name == "new":
        if requested in names:
            raise ValueError("Run already exists")
        with client_type(client.state, requested, client.version) as fresh:
            fresh.send("start")
            fresh.send("configure", profile=starter())
    return requested


def side_command(command, panels):
    if command.name == "mcp" and command.rest not in ("", "side"):
        raise ValueError("Usage: /mcp side")
    if command.name != "mcp" and command.rest not in ("", "open", "close"):
        raise ValueError(f"Usage: /{command.name} [open|close]")
    group = "subagents" if command.name == "subagents" else "side"
    if command.rest != "close":
        panels.open(group)
    elif panels.group == group:
        panels.open(None)


def execute(command, client, workspace, operation, operator, submit):
    """Render immediate command output or schedule the headless operator entry point."""
    if command == "skills" or command.startswith("skills "):
        return str(operator(client, workspace, command, operation)), None, False
    if command.startswith("review "):
        return operator(client, workspace, command, operation), None, False
    starts_turn = command.partition(" ")[0] in ("ask", "edit", "create")
    return None, submit(operator, client, workspace, command, operation), starts_turn
