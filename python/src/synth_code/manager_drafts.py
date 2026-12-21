"""Private draft exchange for owner composers attached to the same native run."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

__all__ = ["exchange"]


def exchange(state: Path, run: str, *, revision: str = "", text: str | None = None) -> dict:
    """Only replace the version the editor actually saw. Never send or journal a draft."""
    from .terminal_manager import _valid_draft

    if not isinstance(revision, str) or (text is not None and not _valid_draft(text)):
        raise ValueError("invalid_manager_draft")
    folder = state / "manager-drafts"
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or folder.stat().st_mode & 0o077:
        raise ValueError("private_manager_drafts_required")
    key = hashlib.sha256(run.encode()).hexdigest()
    path = folder / (key + ".json")
    lock = os.open(folder / (key + ".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock, "r+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
                current = json.load(source)
        except FileNotFoundError:
            current = {"run": run, "revision": "", "text": ""}
        if (not isinstance(current, dict) or current.get("run") != run
                or not isinstance(current.get("revision"), str) or not _valid_draft(current.get("text"))):
            raise ValueError("invalid_manager_draft")
        if text is None or text == current["text"]:
            return {**current, "conflict": False}
        if revision != current["revision"]:
            return {**current, "conflict": True}
        updated = {"run": run, "revision": uuid4().hex, "text": text}
        with NamedTemporaryFile(dir=folder, delete=False) as output:
            tmp = Path(output.name)
            try:
                output.write(json.dumps(updated).encode())
                output.flush()
                tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)
        return {**updated, "conflict": False}
