"""`synth-code blocks`: read this session's panels and change what they show."""
from __future__ import annotations

import argparse
import json
from collections.abc import Mapping
from enum import StrEnum
from typing import assert_never

from .block_examples import Example, source
from .blocks import Block, BlockId, MethodName, describe
from .client import Client, bound_workspace

__all__ = ["BlockAction", "parsers", "run"]


class BlockAction(StrEnum):
    LIST = "list"
    DESCRIBE = "describe"
    CALL = "call"
    CHECK = "check"
    SHOW = "show"
    EXAMPLES = "examples"
    ATTACH = "attach"
    DETACH = "detach"


def parsers(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="block_action", required=True)
    listed = actions.add_parser(BlockAction.LIST, help="List this session's panels")
    shown = actions.add_parser(BlockAction.DESCRIBE, help="Show a panel's rows and methods")
    called = actions.add_parser(BlockAction.CALL, help="Filter, sort or select in a panel")
    checked = actions.add_parser(BlockAction.CHECK, help="Print panel script diagnostics")
    drawn = actions.add_parser(BlockAction.SHOW, help="Draw a panel in this terminal")
    drawn.add_argument("--follow", action="store_true", help="Redraw on change")
    attached = actions.add_parser(BlockAction.ATTACH, help="Open and remember an offered event panel for this thread")
    attached.add_argument("--offer", required=True, help="Offer ID from the local host")
    detached = actions.add_parser(BlockAction.DETACH, help="Forget this thread's saved event panel")
    samples = actions.add_parser(BlockAction.EXAMPLES, help="List or print example panel scripts")
    samples.add_argument("example", nargs="?", choices=[item.value for item in Example], help="Example name")
    for command in (shown, called, drawn, attached):
        command.add_argument("block_id", help="Panel id")
    called.add_argument("block_method", metavar="method", help=", ".join(MethodName))
    called.add_argument("--args", dest="block_args", default="{}", metavar="JSON", help="Method arguments")
    for command in (listed, shown, called, checked, drawn, samples, attached, detached):
        command.add_argument("--json", dest="as_json", action="store_true", help="Print JSON")


def _text(block: Block) -> str:
    from .block_view import block_text

    return "\n".join(block_text(block))


def _event_panel(client: Client, action: BlockAction, args: Mapping[str, object]) -> str | None:
    import sqlite3

    from .blocks import BlockCode, BlockRefused, Stage
    from .plugin_panels import attach_projection, forget_projection
    from .surface_graph import SurfaceGraphError

    try:
        if action is BlockAction.DETACH:
            forget_projection(client)
            return None
        block, offer = args["block_id"], args["offer"]
        if not isinstance(block, str) or not isinstance(offer, str):
            raise BlockRefused(BlockCode.ARG_INVALID, Stage.DECODE, "Invalid panel offer")
        attach_projection(client, block, offer)
        return block
    except BlockRefused:
        raise
    except (OSError, ValueError, sqlite3.Error, SurfaceGraphError) as exc:
        raise BlockRefused(BlockCode.STALE, Stage.APPLY, "Event panel unavailable for this owner and thread") from exc


def run(client: Client, args: Mapping[str, object]) -> str:
    # Every command builds the parser above. Only this one needs the panel runtime.
    from .block_document import show
    from .block_lua import check
    from .block_session import call_block, list_blocks, read_block, summary
    from .block_store import decode_json
    from .panel_script_sources import gather
    from .surface_graph import ActorKind
    from .surface_runtime import refresh_session_panels

    action, as_json = BlockAction(args["block_action"]), args["as_json"]
    match action:
        case BlockAction.LIST:
            blocks = list_blocks(client)
            body: dict[str, object] = {"blocks": [summary(block) for block in blocks]}
            text = "\n".join(f"{block.id}  {block.title}" for block in blocks) or "No panels"
        case BlockAction.DESCRIBE:
            block = read_block(client, BlockId(args["block_id"]))
            body, text = describe(block), _text(block)
        case BlockAction.CALL:
            reply = call_block(client, BlockId(args["block_id"]), args["block_method"], decode_json(args["block_args"]),
                               actor=ActorKind.HUMAN, seen=None)
            body, text = {"answer": reply.answer.to_json(), "block": describe(reply.block)}, _text(reply.block)
        case BlockAction.CHECK:
            # The refresh runs the script on any change nobody has shown it yet, so the report is current.
            report = check(gather(bound_workspace(client)), refresh_session_panels(client))
            body, text = report.to_json(), report.text()
        case BlockAction.SHOW:
            return show(client, BlockId(args["block_id"]), follow=args["follow"], as_json=as_json)
        case BlockAction.ATTACH | BlockAction.DETACH:
            panel = _event_panel(client, action, args)
            body = {"event_panel": panel}
            text = "Event panel detached" if panel is None else f"Attached {panel}"
        case BlockAction.EXAMPLES:
            chosen = tuple(Example) if args["example"] is None else (Example(args["example"]),)
            body = {"examples": {item.value: source(item) for item in chosen}}
            text = "\n".join(chosen) if args["example"] is None else source(chosen[0])
        case _:
            assert_never(action)
    return json.dumps(body, ensure_ascii=True) if as_json else text
