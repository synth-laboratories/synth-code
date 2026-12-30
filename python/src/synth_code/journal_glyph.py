"""Attach-scoped background custody for the run's Glyph producer."""

from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread

from .client import Client
from .limits import LIMITS

__all__ = ["journal_producer_path", "journal_projection"]

_POLL_SECONDS = LIMITS.journal_poll_seconds


def journal_producer_path(client) -> Path:
    run = sha256(client.run.encode()).hexdigest()
    return client.state / "journal-glyph" / (run + ".ndjson")


def _hold_claim(lock: int, stop: Event) -> bool:
    while not stop.is_set():
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            stop.wait(_POLL_SECONDS)
        else:
            return True
    return False


def _project(client, destination: Path, stop: Event) -> None:
    from .trajectory_export import JournalProjector, sync_parent

    # Rebuild the committed prefix before replacing any preceding incarnation.
    # The temporary file lives on the same filesystem and stays locked until exit.
    with (
        TemporaryDirectory(prefix=".projection-", dir=destination.parent) as scratch,
        JournalProjector(client, Path(scratch)) as projector,
    ):
        projector.update()
        if stop.is_set():
            return
        os.replace(projector.path, destination)
        sync_parent(destination)
        destination.with_suffix(".error").unlink(missing_ok=True)
        while not stop.wait(_POLL_SECONDS):
            projector.update()


def _worker(client, stop: Event) -> None:
    destination = journal_producer_path(client)
    try:
        destination.parent.mkdir(mode=0o700, exist_ok=True)
        lock = os.open(
            destination.with_suffix(".lock"),
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
        )
        try:
            if _hold_claim(lock, stop):
                _project(client, destination, stop)
        finally:
            os.close(lock)
    except (OSError, ValueError, KeyError, TypeError) as error:
        if stop.is_set():
            return
        # Keep the previous published projection readable on failure. The log
        # contains typed failure metadata only, never journal or provider text.
        failure = {
            "service": "glyph",
            "stage": "journal_projection",
            "code": "projection_stopped",
            "cause": type(error).__name__,
        }
        path = destination.with_suffix(".error")
        try:
            with path.open("w", encoding="utf-8") as stream:
                json.dump(failure, stream)
        except OSError as log_error:
            raise RuntimeError("glyph journal projection could not report failure") from log_error


@contextmanager
def journal_projection(client, *, defer=False):
    """Keep one owning reader per run, with an optional start after first paint."""
    stop = Event()
    reader = None
    thread = None

    def start():
        nonlocal reader, thread
        if client.viewer is not None or thread is not None or stop.is_set():
            return
        reader = Client(client.state, client.run, client.version)
        thread = Thread(target=_worker, args=(reader, stop), daemon=True, name="glyph-journal")
        thread.start()

    try:
        if not defer:
            start()
        yield start
    finally:
        stop.set()
        if reader is not None and thread is not None:
            reader.close()
            thread.join(timeout=_POLL_SECONDS)
