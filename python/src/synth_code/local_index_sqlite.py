"""Open a coherent local ledger read without creating sidecars for closed WAL files."""

from __future__ import annotations

import os
import sqlite3
import struct
from pathlib import Path
from typing import BinaryIO

from .limits import LIMITS

__all__ = ("LedgerChanged", "open_reader")

_SQLITE_MAGIC = b"SQLite format 3\x00"
_WAL = b"\x02\x02"
_ROLLBACK = b"\x01\x01"
# SQLite stores the read/write format pair after its signature and big-endian page size.
_HEADER_BYTES = len(_SQLITE_MAGIC) + struct.calcsize(">H") + len(_WAL)


class LedgerChanged(OSError):
    """The owner changed the ledger while a closed database was being copied."""


def open_reader(path: Path, stream: BinaryIO, *, max_bytes: int) -> sqlite3.Connection:
    """Take a bounded snapshot for a closed WAL, or use SQLite locking for a live database."""
    header = stream.read(_HEADER_BYTES)
    if len(header) != _HEADER_BYTES or not header.startswith(_SQLITE_MAGIC):
        raise ValueError("invalid_sqlite_header")
    wal, shm = (path.with_name(path.name + extension) for extension in ("-wal", "-shm"))
    if wal.is_symlink() or shm.is_symlink():
        raise PermissionError("symlink_rejected")
    has_wal, has_shm = wal.exists(), shm.exists()
    if has_wal != has_shm:
        raise ValueError("incomplete_wal_sidecars")

    snapshot = None
    sealed = False
    if header.endswith(_WAL) and not has_wal:
        # A sealed checkpoint can exceed the in-memory snapshot budget. Never
        # ignore a live journal or mark an owner-writable database immutable.
        sealed = not (os.fstat(stream.fileno()).st_mode | path.parent.stat().st_mode) & 0o222
        if sealed and os.path.lexists(str(path) + "-journal"):
            raise ValueError("unexpected_rollback_journal")
    if header.endswith(_WAL) and not has_wal and not sealed:
        if not hasattr(sqlite3.Connection, "deserialize"):
            raise ValueError("sqlite_snapshot_unavailable")
        before = os.fstat(stream.fileno())
        if before.st_size < _HEADER_BYTES:
            raise LedgerChanged("ledger_changed_during_read")
        if before.st_size > max_bytes:
            raise ValueError("closed_wal_snapshot_too_large")
        # A private, single-file SQLite memory image requires rollback format.
        snapshot = header.removesuffix(_WAL) + _ROLLBACK + stream.read(before.st_size - _HEADER_BYTES)
        after = path.stat()
        if (
            not os.path.samestat(before, after)
            or before.st_ctime_ns != after.st_ctime_ns
            or len(snapshot) != after.st_size
            or wal.exists()
            or shm.exists()
        ):
            raise LedgerChanged("ledger_changed_during_read")
    uri = path.as_uri() + "?mode=ro" if snapshot is None else ":memory:"
    if sealed:
        uri += "&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=LIMITS.notebook_database_wait_seconds)
    try:
        if snapshot is not None:
            conn.deserialize(snapshot)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        return conn
    except BaseException:
        conn.close()
        raise
