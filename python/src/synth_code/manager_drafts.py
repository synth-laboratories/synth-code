"""Private draft exchange for owner composers attached to the same native run."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .client import Client, Rejected

_FOLDER = "manager-drafts"
_CAPTURE = re.compile(r"[0-9a-f]{32}\Z")

__all__ = ["add_spoken", "exchange", "mark_sending", "take_accepted"]


@dataclass(slots=True)
class _Shared:
    """One run's draft file, held under its lock."""

    path: Path
    run: str
    revision: str
    text: str
    # The input id the text was last sent under, or "" for a draft no client has sent.
    operation: str
    # The last recording whose words were added, so a repeated delivery adds them once.
    capture: str = ""

    def write(self) -> None:
        record = {"run": self.run, "revision": self.revision, "text": self.text,
                  "operation": self.operation, "capture": self.capture}
        with NamedTemporaryFile(dir=self.path.parent, delete=False) as output:
            tmp = Path(output.name)
            try:
                output.write(json.dumps(record).encode())
                output.flush()
                tmp.replace(self.path)
            finally:
                tmp.unlink(missing_ok=True)

    def replace(self, text: str) -> None:
        self.revision, self.text, self.operation = uuid4().hex, text, ""
        self.write()

    def reply(self, *, conflict: bool) -> dict:
        return {"run": self.run, "revision": self.revision, "text": self.text, "conflict": conflict}


@contextmanager
def _held(state: Path, run: str) -> Iterator[_Shared]:
    from .terminal_manager import _valid_draft

    folder = state / _FOLDER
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
        # A draft saved before sends were recorded has no operation.
        if (not isinstance(current, dict) or current.get("run") != run
                or not isinstance(current.get("revision"), str) or not _valid_draft(current.get("text"))
                or not isinstance(operation := current.get("operation", ""), str)
                or not isinstance(capture := current.get("capture", ""), str)):
            raise ValueError("invalid_manager_draft")
        yield _Shared(path, run, current["revision"], current["text"], operation, capture)


def exchange(state: Path, run: str, *, revision: str = "", text: str | None = None) -> dict:
    """Only replace the version the editor actually saw. Never send or journal a draft."""
    from .terminal_manager import _valid_draft

    if not isinstance(revision, str) or (text is not None and not _valid_draft(text)):
        raise ValueError("invalid_manager_draft")
    with _held(state, run) as shared:
        if text is None or text == shared.text:
            return shared.reply(conflict=False)
        if revision != shared.revision:
            return shared.reply(conflict=True)
        shared.replace(text)
        return shared.reply(conflict=False)


def add_spoken(state: Path, run: str, *, capture: str, text: str) -> dict:
    """Add the words of one recording to the draft of the session it was started in.

    RUN is the session shown when the recording began, whatever is shown when its words arrive.
    They follow what is already written there, and nothing is sent. The same recording adds its
    words once. While a send of this draft is unsettled the words are refused, not mixed into it.
    """
    from .terminal_manager import _valid_draft

    if not isinstance(capture, str) or not _CAPTURE.match(capture):
        raise ValueError("invalid_manager_draft")
    if not isinstance(text, str) or not (words := " ".join(text.split())):
        raise ValueError("invalid_manager_draft")
    with _held(state, run) as shared:
        if shared.capture == capture:
            return shared.reply(conflict=False)
        if shared.operation:
            raise ValueError("manager_delivery_unsettled")
        joined = f"{shared.text.rstrip()} {words}" if shared.text.strip() else words
        if not _valid_draft(joined):
            raise ValueError("manager_draft_full")
        shared.capture = capture
        shared.replace(joined)
        return shared.reply(conflict=False)


def mark_sending(state: Path, run: str, *, text: str, operation: str) -> None:
    """Record the id the draft is about to be sent under, so a lost acknowledgement can be settled."""
    if not (state / _FOLDER).exists():
        return  # No client of this state has shared a draft.
    with _held(state, run) as shared:
        if shared.text.strip() == text.strip():
            shared.operation = operation
            shared.write()


def take_accepted(client: Client) -> bool:
    """Empty the draft when the runtime holds the input it was sent as. True when it did.

    The client that sent it may have lost the answer, and the draft may now be open in another one.
    """
    with _held(client.state, client.run) as shared:
        operation = shared.operation
    if not operation or not _received(client, operation):
        return False
    with _held(client.state, client.run) as shared:
        if shared.operation != operation:
            return False
        shared.replace("")
    return True


def _received(client: Client, operation: str) -> bool:
    try:
        return client.send("get_input", id=operation)["id"] == operation
    except Rejected:  # The runtime answered that it has no such input: the draft is unsent.
        return False
