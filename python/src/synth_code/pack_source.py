"""Operator entrypoint for attaching a declared source to an authenticated run."""

from __future__ import annotations

import fcntl
import os
from contextlib import contextmanager
from hashlib import sha256

from synth_code_plugins._sdk.job_binding import JobAnchor
from synth_code_plugins._sdk.push import publish
from synth_code_plugins._sdk.tools import packs


def attach_source(
    client,
    plugin: str,
    source: str,
    endpoint: str | None,
    *,
    turn: str | None = None,
    tool_id: str | None = None,
) -> None:
    if (turn is None) != (tool_id is None):
        raise ValueError("Source launch pins require both --turn and --tool-id")
    available = packs()
    if plugin not in available:
        raise ValueError(f"Unknown bundled pack {plugin}")
    pack = available[plugin]
    if turn is not None and not pack.launch_receipts:
        raise ValueError("This source does not follow external jobs")
    anchor = (
        JobAnchor(client.run, turn, tool_id)
        if turn is not None and tool_id is not None
        else None
    )
    with _feed_claim(client, source):
        publish(client, pack, source, endpoint, pack.follow, anchor=anchor)


@contextmanager
def _feed_claim(client, source: str):
    directory = client.state / "source-feeds"
    directory.mkdir(mode=0o700, exist_ok=True)
    isolate = sha256(f"{client.run}\0{source}".encode()).hexdigest()
    root = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(
            isolate + ".lock",
            os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
            dir_fd=root,
        )
    finally:
        os.close(root)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(
                f"Source {source} already has an attached local feed"
            ) from error
        yield
    finally:
        os.close(fd)
