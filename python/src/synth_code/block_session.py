"""Read and call the blocks of one session, for the command line and MCP.

Everything runs inside `refresh_session_panels`, so it finds only this session's own graph, takes turns with
the Mac app's clicks, and has published the result before it returns.
"""
from __future__ import annotations

import secrets
from collections.abc import Callable, Mapping
from typing import TypeVar

from .block_store import BlockStore, Reply, surface_id
from .blocks import (
    CALL_SCHEMA,
    Block,
    BlockCode,
    BlockId,
    BlockRefused,
    DataRevision,
    Refused,
    Stage,
    visible,
)
from .client import Client
from .surface_graph import ActorKind
from .surface_runtime import refresh_session_panels

__all__ = ["call_block", "list_blocks", "read_block", "summary"]

T = TypeVar("T")


def _inside(client: Client, run: Callable[[BlockStore], T]) -> T:
    results: list[T | BlockRefused] = []

    def keep(blocks: BlockStore) -> None:
        # The refresh also publishes other callers' changes, so a refusal waits until it has finished.
        try:
            results.append(run(blocks))
        except BlockRefused as refused:
            results.append(refused)

    refresh_session_panels(client, call=keep)
    if not results:
        raise BlockRefused(BlockCode.BLOCK_MISSING, Stage.FIND, "This session has no panels")
    result, = results
    if isinstance(result, BlockRefused):
        raise result
    return result


def list_blocks(client: Client) -> tuple[Block, ...]:
    found: list[Block] = []
    refresh_session_panels(client, call=lambda blocks: found.extend(blocks.blocks()))
    return tuple(found)


def read_block(client: Client, block: BlockId) -> Block:
    return _inside(client, lambda blocks: blocks.read(block))


def call_block(
    client: Client, block: BlockId, method: str, args: object, *, actor: ActorKind, seen: DataRevision | None,
) -> Reply:
    """Apply one call. `seen` is the data the caller read. Without it, the call acts on the rows shown now."""
    def run(blocks: BlockStore) -> Reply:
        raw: Mapping[str, object] = {
            "schema": CALL_SCHEMA, "call_id": secrets.token_hex(8), "method": method, "args": args,
            "data_revision": blocks.read(block).data_revision if seen is None else seen,
        }
        return blocks.call(surface_id(block), raw, actor=actor)

    reply = _inside(client, run)
    if isinstance(reply.answer, Refused):
        raise BlockRefused(reply.answer.code, reply.answer.stage, reply.answer.detail)
    return reply


def summary(block: Block) -> dict[str, object]:
    return {"id": block.id, "title": block.title, "type": block.kind.value, "data_revision": block.data_revision,
            "rows_visible": len(visible(block)), "rows_total": len(block.rows)}
