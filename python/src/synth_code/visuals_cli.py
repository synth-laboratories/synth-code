"""Retain and reopen a workspace's sealed Glyph text snapshots."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sqlite3
import time
from argparse import ArgumentParser
from contextlib import ExitStack, closing
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .client import Client
from .installer import JOURNAL_APPLICATION_ID, JOURNAL_VERSION
from .limits import LIMITS
from .session_glyph import existing_studio_socket
from .visuals_registry import (
    RegistryError,
    RegistryErrorCode,
    VisualEntry,
    VisualKind,
    VisualStatus,
    VisualsRegistry,
    _atomic_write_dir_fd,
    _open_nofollow,
    _read_fd_file_nofollow,
    compute_render_receipt_sha256,
    validate_panel_id,
)

_MAX_SNAPSHOT_BYTES = LIMITS.visuals_snapshot_bytes_max
_REGISTRY_FILE = "registry.json"
_JOURNAL_FILE = "journal.sqlite"
_ORIGIN_EVENT_SCAN_LIMIT = LIMITS.visuals_origin_events_max


def register_parser(parser: ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="visuals_action", required=True)
    seal = actions.add_parser("seal", help="Retain a Glyph panel text snapshot")
    seal.add_argument("snapshot", type=Path, help="JSON response from panel_snapshot with format=text")
    seal.add_argument("--visual-id", required=True)
    seal.add_argument("--run-id", required=True)
    seal.add_argument("--source-id", required=True)
    actions.add_parser("reopen", help="Verify and reopen a retained snapshot").add_argument("visual_id")
    counter = actions.add_parser("serve-counter", help="Serve a live local Containers Counter checkpoint")
    counter.add_argument("source_dir", type=Path)
    counter.add_argument("--panel-id", default="studio")
    counter.add_argument("--checkpoint-count", type=int, required=True)
    counter.add_argument("--target", type=int, required=True)
    counter.add_argument("--seed", type=int, required=True)


def run(args: dict[str, Any], *, workspace: Path, state: Path) -> dict[str, Any]:
    workspace = workspace.resolve(strict=True)
    workspace_id = "visuals-" + hashlib.sha256(os.fsencode(workspace)).hexdigest()
    directory = state / "visuals"
    if args["visuals_action"] == "seal":
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    dir_fd = _open_nofollow(directory, "visuals", expect_dir=True)
    assert dir_fd is not None
    try:
        lock = os.open(".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            registry_path = directory / _REGISTRY_FILE
            try:
                registry = VisualsRegistry.load_nofollow(registry_path)
            except RegistryError as error:
                if error.code is not RegistryErrorCode.CONFIG_MISSING or args["visuals_action"] != "seal":
                    raise
                registry = VisualsRegistry()
            if args["visuals_action"] == "seal":
                return _seal(args, registry, registry_path, dir_fd, workspace_id, state, workspace)
            visual_id = validate_panel_id(args["visual_id"])
            entry = registry.get(visual_id, workspace_id=workspace_id)
            if entry.status is not VisualStatus.SEALED:
                raise RegistryError(RegistryErrorCode.RENDER_RECEIPT_REQUIRED, visual_id)
            payload = _read_fd_file_nofollow(dir_fd, f"{visual_id}.txt", "snapshot", max_bytes=_MAX_SNAPSHOT_BYTES)
            receipt = registry.reopen(visual_id, workspace_id=workspace_id, observed_render_payload=payload)
            text = payload.decode("utf-8")
            closed = None
            if entry.origin_run_started_sha256 is not None:
                origin = _native_origin(state, workspace, entry.run_id)
                if origin is not None and origin[0] == entry.origin_run_started_sha256:
                    closed = origin[1]
            registry.save_atomic(registry_path)
            return asdict(receipt) | {"render": text, "origin_conversation_closed": closed}
        finally:
            os.close(lock)
    finally:
        os.close(dir_fd)


def _seal(
    args: dict[str, Any], registry: VisualsRegistry, registry_path: Path, dir_fd: int, workspace_id: str,
    state: Path, workspace: Path,
) -> dict[str, Any]:
    path = args["snapshot"]
    parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        raw = _read_fd_file_nofollow(parent_fd, path.name, "snapshot", max_bytes=_MAX_SNAPSHOT_BYTES)
    finally:
        os.close(parent_fd)
    snapshot = json.loads(raw.decode("utf-8"))
    if (
        not isinstance(snapshot, dict) or snapshot.get("ok") is not True
        or snapshot.get("format") != "text" or not isinstance(snapshot.get("text"), str)
    ):
        raise RegistryError(RegistryErrorCode.INVALID_FIELD, "panel_snapshot_text")
    payload = snapshot["text"].encode("utf-8")
    digest = compute_render_receipt_sha256(payload)
    if snapshot.get("render_receipt_sha256") != digest or snapshot.get("bytes_total") != len(payload):
        raise RegistryError(RegistryErrorCode.RENDER_RECEIPT_MISMATCH, args["visual_id"])
    run_id = args["run_id"]
    panel_id = validate_panel_id(snapshot.get("panel_id"))
    origin = _native_origin(state, workspace, run_id, panel_source=(panel_id, args["source_id"]))
    origin_start = None
    if origin is not None and _live_render_matches(state, workspace, run_id, panel_id, snapshot):
        origin_start = origin[0]
    now = time.time_ns()
    entry = registry.register(VisualEntry(
        visual_id=args["visual_id"], title=snapshot.get("title"), view_id=snapshot.get("panel_id"),
        kind=VisualKind.PANEL, status=VisualStatus.SEALED, workspace_id=workspace_id,
        run_id=args["run_id"], source_id=args["source_id"], revision=0, created_at_ns=now,
        last_opened_at_ns=now, render_receipt_sha256=digest,
        origin_conversation_id=args["run_id"] if origin_start is not None else None,
        origin_run_started_sha256=origin_start,
    ))
    # Publish the manifest only once its verified plaintext exists durably.
    _atomic_write_dir_fd(dir_fd, f"{entry.visual_id}.txt", payload, mode=0o600)
    registry.save_atomic(registry_path)
    return entry.to_dict()


def _live_render_matches(state: Path, workspace: Path, run: str, panel: str, snapshot: dict[str, Any]) -> bool:
    from synth_glyph.studio.control import ControlError, uds_call

    parameters = {"format": "text", "width": snapshot.get("width"), "height": snapshot.get("height")}
    try:
        with Client(state.resolve(strict=True), run) as client:
            socket = existing_studio_socket(client, workspace, panel)
        current = uds_call(socket, "snapshot", parameters, timeout=LIMITS.visuals_snapshot_timeout_seconds)
    except (ControlError, OSError, RegistryError):
        return False
    return (
        current.get("ok") is True and current.get("format") == "text" and current.get("panel_id") == panel
        and current.get("text") == snapshot["text"]
        and current.get("render_receipt_sha256") == snapshot["render_receipt_sha256"]
    )


def _native_origin(
    state: Path, workspace: Path, run: str, *, panel_source: tuple[str, str] | None = None,
) -> tuple[str, bool | None] | None:
    """Read a native v2 run and its matching terminal fact without starting a daemon."""
    try:
        with ExitStack() as resources:
            directory = _open_nofollow(state, "native state", expect_dir=True, allow_missing=True)
            if directory is None:
                return None
            resources.callback(os.close, directory)
            for filename in (_JOURNAL_FILE, _JOURNAL_FILE + "-wal", _JOURNAL_FILE + "-shm"):
                descriptor = _open_nofollow(
                    filename, filename, expect_dir=False, dir_fd=directory, allow_missing=True,
                )
                if descriptor is None and filename == _JOURNAL_FILE:
                    return None
                if descriptor is not None:
                    resources.callback(os.close, descriptor)
            journal = (state / _JOURNAL_FILE).absolute()
            db = resources.enter_context(closing(sqlite3.connect(
                journal.as_uri() + "?mode=ro", uri=True, timeout=LIMITS.visuals_origin_query_timeout_seconds,
            )))
            db.execute("PRAGMA query_only = ON")
            db.execute("BEGIN")
            if db.execute("PRAGMA application_id").fetchone() != (JOURNAL_APPLICATION_ID,):
                return None
            if db.execute("PRAGMA user_version").fetchone() != (JOURNAL_VERSION,):
                return None
            if db.execute("SELECT target FROM binding WHERE id = 1").fetchone() != (str(workspace),):
                return None
            if panel_source is not None:
                panel, source = panel_source
                matched = db.execute(
                    """SELECT 1 FROM (
                           SELECT kind, payload FROM events WHERE run = ? ORDER BY seq DESC LIMIT ?
                       ) WHERE kind = 'glyph.view_intent.received'
                         AND json_extract(payload, '$.panel_id') = ?
                         AND json_extract(payload, '$.payload.source_id') = ? LIMIT 1""",
                    (run, _ORIGIN_EVENT_SCAN_LIMIT, panel, source),
                ).fetchone()
                if matched is None:
                    return None
            observation = db.execute(
                """SELECT start.payload, start_time.at, state.phase, ending.phase, finish.kind
                   FROM events start
                   JOIN event_time start_time ON start_time.run = start.run AND start_time.seq = start.seq
                   JOIN run_state state ON state.run = start.run
                   LEFT JOIN endings ending ON ending.run = start.run
                   LEFT JOIN events finish ON finish.run = ending.run AND finish.seq = ending.seq
                   WHERE start.run = ? AND start.seq = 1 AND start.kind = 'run.started'""",
                (run,),
            ).fetchone()
    except (OSError, RegistryError, sqlite3.Error):
        return None
    if observation is None:
        return None
    payload, started_at, phase, end_phase, end_kind = observation
    origin_sha = compute_render_receipt_sha256({"run": run, "started_at": started_at, "payload": payload})
    if phase == end_phase and phase in {"finished", "cancelled"} and end_kind == "run.finished":
        return origin_sha, True
    if phase == "active" and end_phase is None and end_kind is None:
        return origin_sha, False
    return origin_sha, None
