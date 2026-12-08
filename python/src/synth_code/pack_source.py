"""Operator entrypoint for attaching a declared source to an authenticated run."""

from __future__ import annotations

import fcntl
import os
import signal
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256

from synth_code_plugins._sdk.contracts import (
    ContractError,
    Density,
    Refusal,
    RefusalCode,
    SourceProducer,
)
from synth_code_plugins._sdk.job_binding import JobAnchor
from synth_code_plugins._sdk.push import publish
from synth_code_plugins._sdk.tools import packs

from .glyph_registration import local_glyph_path, register_glyph_source


def attach_source(
    client,
    plugin: str,
    source: str,
    endpoint: str | None,
    *,
    source_spec: str | None = None,
    turn: str | None = None,
    tool_id: str | None = None,
    journal_projection: bool = False,
) -> None:
    if (turn is None) != (tool_id is None):
        raise ValueError("Source launch pins require both --turn and --tool-id")
    available = packs(include={plugin})
    if plugin not in available:
        from synth_code.edition import BUILD_EDITION, Edition

        if BUILD_EDITION is Edition.PUBLIC:
            from synth_code_plugins._sdk.backend_environment import PUBLIC_PACKS
            from synth_code_plugins._sdk.backend_process import BackendRefused

            if plugin in PUBLIC_PACKS:
                raise BackendRefused("plugin_disabled", "source", "approved_enable_required")
        raise ValueError(f"Unknown bundled pack {plugin}")
    pack = available[plugin]
    if source_spec is not None:
        manifest = pack.manifest
        declared = next(
            (spec for spec in manifest.sources if spec.id == source_spec), None
        )
        if declared is None:
            raise ContractError(
                Refusal(
                    RefusalCode.DIALECT_UNKNOWN,
                    plugin,
                    source_spec,
                    "Source specification is not declared by this pack",
                )
            )
        panels = tuple(
            panel for panel in manifest.panels if source_spec in panel.sources
        )
        panel_ids = {panel.id for panel in panels}
        views = tuple(view for view in manifest.views if view.panel in panel_ids)
        if turn is not None and not any(
            view.density == Density.COMPACT for view in views
        ):
            raise ContractError(
                Refusal(
                    RefusalCode.PAYLOAD_INVALID,
                    plugin,
                    source_spec,
                    "This source specification does not declare a compact view for a launch pin",
                )
            )
        pack = replace(
            pack,
            manifest=replace(
                manifest,
                sources=(declared,),
                panels=panels,
                views=views,
            ),
        )
    if turn is not None and not pack.launch_receipts:
        raise ValueError("This source does not follow external jobs")
    anchor = (
        JobAnchor(client.run, turn, tool_id)
        if turn is not None and tool_id is not None
        else None
    )
    with _stop_signals(), _feed_claim(client, source):
        glyph_path = _glyph_producer_path(pack.manifest, endpoint, journal_projection)
        if glyph_path is not None:
            register_glyph_source(client, source, glyph_path)
        adapter = pack.follow
        if plugin == "harbor" and endpoint is not None:
            from .harbor_source import JOB_REFERENCE, live_feed

            if endpoint.startswith(JOB_REFERENCE):
                adapter = live_feed(client, endpoint)
                endpoint = None
        publish(client, pack, source, endpoint, adapter, anchor=anchor)


def _glyph_producer_path(manifest, endpoint, journal_projection):
    """The local Glyph producer path this feed follows, or ``None``.

    Producers are plugin data: a source declares ``producer = "glyph"`` in its
    ``plugin.toml``; a feed without a source specification follows the pack's first source.
    The journal projection is excluded: the bridge would journal the journal back into itself.
    """
    followed = manifest.sources[0] if manifest.sources else None
    if journal_projection or followed is None or followed.producer is not SourceProducer.GLYPH:
        return None
    return local_glyph_path(endpoint)


def _stop_feed(signum, frame):
    raise KeyboardInterrupt(signal.Signals(signum).name)


@contextmanager
def _stop_signals():
    """Make SIGTERM and SIGINT stop the feed through its clean KeyboardInterrupt path.

    A feed launched as a background job of a non-interactive shell inherits
    SIGINT as ignored, and supervisors stop children with SIGTERM; either way
    the feed must mark its source stale, unmount, and exit 0.
    """
    previous = {
        signum: signal.signal(signum, _stop_feed)
        for signum in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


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
