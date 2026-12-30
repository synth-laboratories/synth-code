"""Private draft exchange for owner composers attached to the same native run."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .client import Client, Rejected

_FOLDER = "manager-drafts"
_CAPTURE = re.compile(r"[0-9a-f]{32}\Z")

__all__ = ["account_scope", "add_spoken", "exchange", "mark_sending", "take_accepted"]


def account_scope(run: str) -> str:
    """A run-local opaque identity, shared by desktop and terminal. No network or renewal."""
    from . import account, codex_sub, enrollment, shoal
    from .account_http import AdapterError
    from .edition import beta_env
    from .sign_in_token import AuthorityRefused, sign_in_mark

    identities = []
    try:
        auth = codex_sub.read_auth()
    except shoal.ShoalError as exc:
        path = codex_sub.auth_path()
        if exc.code != "codex_auth_missing" or (path is not None and os.path.lexists(path)):
            raise ValueError("manager_identity_unavailable") from exc
    else:
        identities.append(codex_sub.account_fingerprint(hashlib.sha256(run.encode()).hexdigest(), auth))
    configured = beta_env("SYNTH_AUTH_FILE")
    store = Path(configured).expanduser() if configured else Path.home() / ".config/synth/credentials.json"
    if customer := beta_env("SYNTH_CODE_CUSTOMER_KEY"):
        identities.append(["customer", customer])
    if os.path.lexists(store):
        try:
            authority = account.authority()
            records = authority.read_tokens()
            lease, consent = enrollment.stored_lease(records.get(enrollment.SHOAL))
            if lease is not None:
                if not isinstance(consent, dict) or not isinstance(consent.get("binding"), dict):
                    raise ValueError("manager_identity_unavailable")
                person = enrollment.person(consent["binding"])
                if not all(isinstance(value, str) and value for value in person.values()):
                    raise ValueError("manager_identity_unavailable")
                identities.append(person)
            # A stale lease must never mask a changed primary sign-in.
            if (record := records.get(authority.api_base)) is not None:
                identities.append([authority.api_base, sign_in_mark(record) or record.access_token])
        except (AdapterError, AuthorityRefused, OSError, shoal.ShoalError, ValueError) as exc:
            raise ValueError("manager_identity_unavailable") from exc
    if not identities:
        return ""  # Offline drafts keep the original local-owner namespace.
    return hashlib.sha256(json.dumps(["draft.v1", run, identities], sort_keys=True).encode()).hexdigest()


def _sync_dir(folder: Path) -> None:
    dir_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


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
        record = {
            "run": self.run,
            "revision": self.revision,
            "text": self.text,
            "operation": self.operation,
            "capture": self.capture,
        }
        encoded = json.dumps(record).encode("utf-8")
        folder = self.path.parent
        tmp = folder / f".pending-{self.path.name}-{uuid4().hex}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "wb") as output:
                os.fchmod(output.fileno(), 0o600)
                output.write(encoded)
                output.flush()
                os.fsync(output.fileno())
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)
        _sync_dir(folder)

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
    folder_info = folder.lstat()
    if not stat.S_ISDIR(folder_info.st_mode) or folder_info.st_uid != os.getuid() or (folder_info.st_mode & 0o077):
        raise ValueError("private_manager_drafts_required")
    scope = account_scope(run)
    key = scope or hashlib.sha256(run.encode()).hexdigest()
    path = folder / (key + ".json")
    lock = os.open(folder / (key + ".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock, "r+") as handle:
        lock_info = os.fstat(handle.fileno())
        if not stat.S_ISREG(lock_info.st_mode) or lock_info.st_uid != os.getuid() or (lock_info.st_mode & 0o077):
            raise ValueError("private_manager_drafts_required")
        fcntl.flock(handle, fcntl.LOCK_EX)
        if account_scope(run) != scope:
            raise ValueError("manager_target_changed")
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077):
                    raise ValueError("private_manager_drafts_required")
                current = json.load(source)
        except FileNotFoundError:
            current = {"run": run, "revision": scope[:32], "text": ""}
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


def add_spoken(state: Path, run: str, *, capture: str, text: str, scope: str = "") -> dict:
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
        if shared.path.stem != (scope or hashlib.sha256(run.encode()).hexdigest()):
            raise ValueError("manager_target_changed")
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
        source = shared.path
    if not operation or not _received(client, operation):
        return False
    with _held(client.state, client.run) as shared:
        if shared.path != source or shared.operation != operation:
            return False
        shared.replace("")
    return True


def _received(client: Client, operation: str) -> bool:
    try:
        return client.send("get_input", id=operation)["id"] == operation
    except Rejected:  # The runtime answered that it has no such input: the draft is unsent.
        return False
