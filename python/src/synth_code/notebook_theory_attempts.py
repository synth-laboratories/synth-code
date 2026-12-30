"""The owner's own words on a kept proof attempt.

A reason lives in its own file beside the receipt, so writing one never touches the record of the check.
It is answered only to the owner's page: a receipt that is read by, or handed to, anyone else does not hold it.
"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from synth_code.notebook_lock import let_go
from synth_code.notebook_project import ProjectError, ProjectErrorCode, _read, _write
from synth_code.notebook_theory_source import TheoryError

from .limits import LIMITS

__all__ = ["Reason", "reasons", "save_reason"]

_REASON_CHARS_MAX = LIMITS.notebook_theory_reason_chars_max


@dataclass(frozen=True, slots=True)
class Reason:
    """What the owner wrote at one time. An empty text takes the earlier one back."""

    text: str
    written_at: str


def _filename(receipt_id: str) -> str:
    # Not `theory-…`: that name means a receipt to everything that lists them.
    return f"attempt-reason-{receipt_id}.json"


def _history(descriptor: int, receipt_id: str) -> tuple[Reason, ...]:
    """Every reason written for one attempt, oldest first."""
    filename = _filename(receipt_id)
    try:
        raw = _read(descriptor, filename)
    except ProjectError as exc:
        if exc.code is ProjectErrorCode.MISSING:
            return ()
        raise
    try:
        return tuple(Reason(**item) for item in json.loads(raw)["reasons"])
    except (ValueError, KeyError, TypeError) as exc:
        raise TheoryError(f"kept reason unreadable: {filename}: {exc}") from exc


def reasons(owner: Path, receipt_ids: Iterable[str]) -> dict[str, dict[str, str]]:
    """The reason that stands now for each attempt that has one."""
    descriptor = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        kept = {receipt_id: _history(descriptor, receipt_id) for receipt_id in receipt_ids}
    finally:
        os.close(descriptor)
    return {receipt_id: asdict(written[-1]) for receipt_id, written in kept.items() if written and written[-1].text}


def save_reason(owner: Path, receipt_id: str, text: object) -> dict[str, str]:
    """Add TEXT as the reason of an attempt that the caller has found in this project."""
    if not isinstance(text, str):
        raise TheoryError("reason must be text")
    said = " ".join(text.split())
    if len(said) > _REASON_CHARS_MAX:
        raise TheoryError(f"reason has {len(said)} characters, limit {_REASON_CHARS_MAX}")
    reason = Reason(said, datetime.now(UTC).isoformat())
    descriptor = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        written = (*_history(descriptor, receipt_id), reason)
        record = {"receipt_id": receipt_id, "reasons": [asdict(item) for item in written]}
        _write(descriptor, _filename(receipt_id), json.dumps(record, ensure_ascii=True, sort_keys=True).encode())
    finally:
        let_go(descriptor)
    return asdict(reason)
