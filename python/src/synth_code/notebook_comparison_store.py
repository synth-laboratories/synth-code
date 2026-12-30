"""Persist comparison artifacts and match interrupted pin operations to the original evidence."""

from __future__ import annotations

import fcntl
import hashlib
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from . import notebook_review as review
from .limits import LIMITS
from .notebook_lock import let_go

__all__ = ("CompareError", "CompareErrorCode", "pin_operations", "prepare_artifact")


class CompareErrorCode(StrEnum):
    INVALID = "invalid_comparison"
    FILTER = "invalid_comparison_filter"
    MISSING = "unknown_comparison_target"
    UNAPPROVED = "comparison_approval_required"
    CONFLICT = "comparison_conflict"
    NOT_CURRENT = "comparison_not_current"
    PRIVACY = "comparison_privacy_leak"
    LIMIT = "comparison_trial_limit"


class CompareError(ValueError):
    """Typed refusal for multi-run comparison, filtering, or evidence pinning."""

    def __init__(self, code: CompareErrorCode, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def write_new_artifact(root: Path, filename: str, data: bytes) -> None:
    try:
        with review._directory(root, ()) as directory:
            tmp = f".compare-{uuid4().hex}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    os.link(tmp, filename, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                except FileExistsError as exc:
                    raise CompareError(
                        CompareErrorCode.CONFLICT, "comparison artifact already exists; choose a new filename"
                    ) from exc
            finally:
                os.unlink(tmp, dir_fd=directory)
                os.fsync(directory)
    except CompareError:
        raise
    except (review.ReviewError, OSError) as exc:
        raise CompareError(CompareErrorCode.INVALID, f"cannot write comparison artifact: {exc}") from exc


def read_existing_artifact_sha256(root: Path, filename: str) -> str | None:
    try:
        with review._directory(root, ()) as directory:
            try:
                fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            except FileNotFoundError:
                return None
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise CompareError(CompareErrorCode.CONFLICT, "comparison artifact path is unsafe")
                data = stream.read(LIMITS.notebook_evidence_source_copied_bytes_max + 1)
            if len(data) > LIMITS.notebook_evidence_source_copied_bytes_max:
                raise CompareError(CompareErrorCode.CONFLICT, "comparison artifact exceeds size limit")
            return hashlib.sha256(data).hexdigest()
    except CompareError:
        raise
    except (review.ReviewError, OSError) as exc:
        raise CompareError(CompareErrorCode.CONFLICT, f"cannot verify existing comparison artifact: {exc}") from exc


@contextmanager
def pin_operations(owner: Path) -> Iterator[sqlite3.Connection]:
    """Serialize receipt creation and promotion without holding a SQL transaction across file I/O."""
    from . import notebook_experiment as exp

    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        descriptor = os.open(owner / "comparison-pins.lock", flags, 0o600)
    except OSError as exc:
        raise CompareError(CompareErrorCode.CONFLICT, "cannot open comparison pin lock") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise CompareError(CompareErrorCode.CONFLICT, "unsafe comparison lock")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CompareError(CompareErrorCode.CONFLICT, "comparison pin in progress") from exc
        with closing(exp._connect(owner)) as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS compare_pin_ops (
                    project TEXT NOT NULL,
                    operation_id TEXT NOT NULL,
                    approval_digest TEXT NOT NULL,
                    artifact_path TEXT NOT NULL,
                    artifact_sha256 TEXT NOT NULL,
                    pin_revision TEXT,
                    PRIMARY KEY(project, operation_id)
                )"""
            )
            yield conn
    finally:
        let_go(descriptor)


def prepare_artifact(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    operation_key: str,
    approval_digest: str,
    root: Path,
    filename: str,
    data: bytes,
    digest: str,
    existing: sqlite3.Row | None,
) -> None:
    """Retain a durable intent before linking a new receipt. Retry only identical bytes."""
    disk_digest = read_existing_artifact_sha256(root, filename)
    if existing is None:
        if disk_digest is not None:
            raise CompareError(CompareErrorCode.CONFLICT, "comparison artifact already exists; choose a new filename")
        conn.execute(
            """INSERT INTO compare_pin_ops
               (project, operation_id, approval_digest, artifact_path, artifact_sha256)
               VALUES (?, ?, ?, ?, ?)""",
            (project_id, operation_key, approval_digest, filename, digest),
        )
    elif disk_digest is not None or existing["pin_revision"] is not None:
        if disk_digest != digest:
            raise CompareError(CompareErrorCode.CONFLICT, "comparison artifact missing or changed")
        return
    write_new_artifact(root, filename, data)
