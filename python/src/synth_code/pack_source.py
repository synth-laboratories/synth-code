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

from .client import Rejected
from .glyph_registration import local_glyph_path, register_glyph_source
from .hillclimb_evidence import bind_attached_run


class SourceClaimBusy(Rejected):
    """Typed refusal when another local publisher already holds a source's feed lock."""

    def __init__(self, *, run: str, source: str, holder_pid: int | None = None) -> None:
        self.code = "source_claim_busy"
        self.stage = "source_claim"
        self.holder_pid = holder_pid
        holder = f" (pid {holder_pid})" if holder_pid is not None else ""
        self.cause = (
            f"local_source_lock_held:pid={holder_pid}"
            if holder_pid is not None
            else "local_source_lock_held"
        )
        self.detail = f"Source {source} already has an attached local feed{holder}"
        self.next_action = (
            f"Retry attaching source {source} after the active publisher{holder} releases custody."
        )
        ids: dict[str, object] = {"run": run, "source": source}
        if holder_pid is not None:
            ids["holder_pid"] = holder_pid
        super().__init__(
            self.detail,
            refusal={
                "code": self.code,
                "service": "synth-code-cli",
                "stage": self.stage,
                "cause": self.cause,
                "detail": self.detail,
                "next_action": self.next_action,
                "retryable": True,
                "ids": ids,
            },
        )

    def payload(self) -> dict[str, object]:
        return dict(self.refusal)


def _read_lock_holder_pid(fd: int) -> int | None:
    """Read a bounded positive 32-bit decimal PID from an already-opened feed lock file."""
    limit_bytes = len(str(2**31)) + 2
    try:
        raw = os.pread(fd, limit_bytes, 0)
    except OSError:
        return None
    if len(raw) == limit_bytes and not raw.endswith(b"\n"):
        return None
    text = raw.decode("ascii", errors="strict").strip() if raw.isascii() else ""
    if not text or not text.isdigit():
        return None
    pid = int(text)
    return pid if 0 < pid < 2**31 else None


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
    from synth_code.edition import BUILD_EDITION, Edition
    from synth_code_plugins._sdk.backend_environment import INLINE_APPROVAL_PACKS

    from . import downloaded_packs
    from .extension_downloads import DownloadRefused
    from .plugin_commands import InlineApproval

    approval = None
    if plugin in INLINE_APPROVAL_PACKS and (BUILD_EDITION is Edition.PUBLIC or plugin == "gepa-ai"):
        approval = InlineApproval(client, plugin)
    if plugin in downloaded_packs.CATALOG:
        if client.viewer is not None:
            raise DownloadRefused("pack_owner_required", "Downloaded pack sources require the owner")
        if plugin not in downloaded_packs.installed():
            raise DownloadRefused(
                "pack_not_installed", f"Pack {plugin} is not installed. Use synth-code plugins download.",
            )
        available = {plugin: downloaded_packs.load(plugin)}
    else:
        available = packs(include={plugin})
    if plugin not in available:
        if BUILD_EDITION is Edition.PUBLIC or plugin == "econ":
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
        if approval is not None:
            approval.require_current()
        glyph_path = _glyph_producer_path(pack.manifest, endpoint, journal_projection)
        if glyph_path is not None:
            register_glyph_source(client, source, glyph_path)
        # Side agents read the followed Hillclimb run's evidence (SYN-6492).
        bind_attached_run(client, plugin, source_spec, endpoint)
        adapter = pack.follow
        if plugin == "harbor" and endpoint is not None:
            from .harbor_source import JOB_REFERENCE, live_feed

            if endpoint.startswith(JOB_REFERENCE):
                adapter = live_feed(client, endpoint)
                endpoint = None
        if approval is None:
            publish(client, pack, source, endpoint, adapter, anchor=anchor)
        else:
            publish(client, pack, source, endpoint, adapter, anchor=anchor, require_enabled=approval.require_current)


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
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
            dir_fd=root,
        )
    finally:
        os.close(root)
    acquired = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise SourceClaimBusy(
                run=client.run,
                source=source,
                holder_pid=_read_lock_holder_pid(fd),
            ) from error
        acquired = True
        os.ftruncate(fd, 0)
        os.pwrite(fd, f"{os.getpid()}\n".encode("ascii"), 0)
        yield
    finally:
        if acquired:
            try:
                os.ftruncate(fd, 0)
            except OSError:
                pass
        os.close(fd)
