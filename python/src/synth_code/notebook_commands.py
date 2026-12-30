"""The arguments of ``synth notebook``, and its commands that the studio answers."""

from __future__ import annotations

import json

from . import notebook_chautauqua_cli as chautauqua_cli
from . import notebook_provider_cli as provider_cli
from . import notebook_workflow_cli as workflow_cli
from .edition import Feature, feature_available

__all__ = ["DOORS", "dispatch_door", "local_parsers", "parsers"]

DOORS = {
    "paper": ("paper", "builds"),
    "lean": ("theory", "list"),
    "experiment": ("experiment", "cell_history"),
    "decisions": ("review", "list"),
    "local-store": ("local_store", "status"),
}


def dispatch_door(project, owner_dir, action, params):
    """One studio action by name, for a person without the app."""
    from . import notebook_studio

    domain, default_op = DOORS[action]
    op = str(params.get("op") or default_op).strip() or default_op
    raw = params.get("params")
    parsed = json.loads(raw) if isinstance(raw, str) else (raw or {})
    if not isinstance(parsed, dict):
        return {"error": "invalid_params"}
    try:
        request = {"action": f"{domain}/{op}", "params": parsed, "project_id": project.read().project_id}
        return notebook_studio.respond(project.root.resolve(), owner_dir, request)
    except notebook_studio.StudioError as exc:
        return {"error": str(exc.code)}


def parsers(parser, *, available=feature_available):
    """Every command of ``synth notebook``."""
    commands = local_parsers(parser)
    if not available(Feature.INDEX):
        return
    # Command line only: it needs a terminal to confirm in, which a slash command does not have.
    ask = commands.add_parser("ask-index", help="Preview a question to Synth Index about selected notes, then send it")
    ask.add_argument("--block", action="append", required=True, metavar="ID", help="The note to ask about")
    part = ask.add_mutually_exclusive_group()
    part.add_argument("--paragraph", action="append", type=int, metavar="N", help="Send only this paragraph. Repeat for more")
    part.add_argument("--passage", action="store_true", help="Send only text of the note that you paste when asked")
    part.add_argument("--whole-note", action="store_true", help="Send all of the note. Repeat --block for more notes")
    ask.add_argument("--collection", help="Search only this collection")
    ask.add_argument("--findings-only", action="store_true", help="Rank findings; no model reads the question")
    ask.add_argument("--attempt", type=int, choices=range(1, 10), default=1, help="Raise it to pay for a new search")
    pins = commands.add_parser("index-pins", help="Show the Synth Index citations pinned here. Free")
    pins.add_argument("--release", metavar="PIN", help="Approve one restricted citation for export")
    commands.add_parser("index-account", help="Print a mark of the signed-in account, for the notebook app. Free")
    sources = commands.add_parser("index-sources", help="Show or choose what the next Synth Index questions in this folder search. Free")
    choice = sources.add_mutually_exclusive_group()
    choice.add_argument("--choose", action="append", metavar="ID", help="Search only this source. Repeat for more of one kind")
    choice.add_argument("--clear", action="store_true", help="Forget the choice")


def local_parsers(parser):
    """The commands that a terminal line and a slash command share."""
    commands = parser.add_subparsers(dest="notebook_action", required=True)
    commands.add_parser("search").add_argument("query")
    opened = commands.add_parser("open")
    opened.add_argument("target_id")
    opened.add_argument("--revision")
    opened.add_argument("--beside", action="store_true")
    opened.add_argument("--text-only", action="store_true")
    capture = commands.add_parser("capture")
    capture.add_argument("text")
    capture.add_argument("--revision", required=True)
    capture.add_argument("--thread-id", required=True)
    capture.add_argument("--capture-id", required=True)
    capture.add_argument("--page-id")
    capture.add_argument("--question-id")
    chautauqua_cli.add_parsers(commands)
    workflow_cli.add_parsers(commands)
    provider_cli.register_provider_cli(commands)
    for door, (_domain, default_op) in DOORS.items():
        sub = commands.add_parser(door)
        sub.add_argument("op", nargs="?", default=default_op)
        sub.add_argument("--params", default="{}")
    return commands
