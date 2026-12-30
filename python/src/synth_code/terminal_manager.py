"""Run-bound native Manager drafts and explicit owner delivery from Rex."""

from __future__ import annotations

import curses
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

from .agent_accounts import ACCOUNTS
from .client import Client
from .history_wire import written_parts
from .paste_blob import PasteBuffer, paste_tokens
from .view import InputEventKind, apply_composer_edit, composer_line_move, is_composer_text

__all__ = ["ManagerComposer"]

_SHARED_DRAFT_FOLDER = "manager-drafts"

_REFUSALS = {
    **{account.sign_in_required: f"Manager needs {account.label} sign-in" for account in ACCOUNTS},
    "desktop_session_changed": "Manager session changed",
    "invalid_desktop_message": "Manager message is invalid",
    "manager_explicit_routing": "This composer sends only to Manager",
    "manager_model_unverified": "Manager model is unavailable",
    "manager_provider_unavailable": "Manager provider is unavailable",
    "manager_target_changed": "Manager target changed",
    "manager_unavailable": "Manager unavailable",
    "owner_required": "Manager requires the local owner",
    "workspace_changed": "Manager workspace changed",
}
_TARGET_REFUSALS = {
    *(account.sign_in_required for account in ACCOUNTS),
    "manager_model_unverified",
    "manager_provider_unavailable",
    "manager_target_changed",
    "manager_unavailable",
}


@dataclass(frozen=True, slots=True)
class _Address:
    epoch: str
    revision: str
    provider: str
    model: str


@dataclass(frozen=True, slots=True)
class _Attempt:
    run: str
    workspace: str
    text: str
    operation: str
    address: _Address

    def arguments(self):
        return {
            "epoch": self.address.epoch, "target_revision": self.address.revision,
            "text": self.text, "operation": self.operation,
        }


def _valid_draft(text):
    from .companion.cli import MANAGER_INPUT_BYTES_MAX

    return (
        isinstance(text, str) and "\0" not in text
        and len(text.encode()) <= MANAGER_INPUT_BYTES_MAX and not paste_tokens(text)
    )


def _address(client, workspace):
    from .companion.cli import terminal_manager_target
    from .companion.storage import Local

    epoch, target = terminal_manager_target(Local(client, workspace))
    if not target["available"]:
        raise ValueError(target["reason"] or "manager_unavailable")
    fields = (epoch, target.get("revision"), target.get("provider"), target.get("model"))
    if any(not isinstance(field, str) or not field for field in fields):
        raise ValueError("manager_model_unverified")
    return _Address(*fields)


def _send(client, workspace, attempt):
    if client.run != attempt.run or str(workspace.resolve()) != attempt.workspace:
        raise ValueError("desktop_session_changed")
    from .companion.cli import send_terminal_manager
    from .companion.storage import Local

    receipt = send_terminal_manager(Local(client, workspace), attempt.arguments())
    if (
        receipt.get("operation") != attempt.operation or receipt.get("recipient") != "manager"
        or receipt.get("target_revision") != attempt.address.revision
        or receipt.get("provider") != attempt.address.provider
        or receipt.get("model") != attempt.address.model
        or type(receipt.get("seq")) is not int or receipt["seq"] <= 0
    ):
        raise ValueError("delivery_unconfirmed")


def _accepts(event, run, text):
    """Whether EVENT is Core's record of the owner's Manager input TEXT in RUN, from any client."""
    if event.get("run", run) != run or event["kind"] != "input.received":
        return False
    body = event["payload"]
    return body.get("target") == "manager" and body.get("from") == "owner" and (
        written_parts(body) == [{"type": "text", "text": text}]
    )


def _committed(attempt, timeline):
    for event in reversed(timeline):
        if event.get("run") != attempt.run or event["kind"] != "input.received":
            continue
        body = event["payload"]
        if body.get("id") == attempt.operation:
            return body.get("target") == "manager" and body.get("from") == "owner" and (
                body.get("parts") == [{"type": "text", "text": attempt.text}]
            )
    return False


class ManagerComposer:
    """Keep Manager's draft, cursor and in-doubt operation apart from Core's queue."""

    def __init__(self, run, saved, *, defer_empty: bool = False):
        self.run = run
        self.active = False
        self.text = ""
        self.caret = 0
        self.attempt = None
        self.status = ""
        self._paste = None
        self._work = None
        self._preparing = False
        self._retry = False
        self._invalid_attempt = False
        self._unreadable_attempt = None
        self._profile_revision = None
        self._request_revision = None
        self._target_notice = None
        # Journal seqs already read, and the seq the draft last changed at: only a Manager input
        # Core records after it is this draft's accepted send (qua3).
        self._shared_revision = ""
        self._shared_text = ""
        self._scanned = 0
        self._since = 0
        # None is also the failed-lookup state. Only an explicitly empty attachment may defer.
        self._scope: str | None = None
        self._deferred = defer_empty and saved is None
        if self._deferred:
            return
        from .manager_drafts import account_scope

        try:
            self._scope = account_scope(run)
        except (OSError, ValueError):
            self.status = "Manager draft unavailable"
            return
        if not isinstance(saved, dict) or saved.get("run") != run or saved.get("scope", "") != self._scope:
            return
        since = saved.get("since")
        self._since = since if type(since) is int and since >= 0 else 0
        draft = saved.get("text", "")
        if not _valid_draft(draft):
            return
        revision = saved.get("shared_revision")
        if isinstance(revision, str) and revision:
            self._shared_revision, self._shared_text = revision, draft
        self.active = saved.get("active") is True
        self.text = draft
        caret = saved.get("caret")
        self.caret = min(max(0, caret), len(draft)) if type(caret) is int else len(draft)
        attempted = saved.get("attempt")
        if attempted is None:
            return
        if not isinstance(attempted, dict) or attempted.get("run") != run:
            self._invalid_attempt = True
            self._unreadable_attempt = attempted
            self.status = "Manager delivery record unavailable"
            return
        raw_address = attempted.get("address")
        fields = ("epoch", "revision", "provider", "model")
        identity = attempted.get("operation")
        workspace = attempted.get("workspace")
        if (
            attempted.get("text") != draft or not draft.strip()
            or not isinstance(workspace, str) or not Path(workspace).is_absolute()
            or not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{32}", identity)
            or not isinstance(raw_address, dict)
            or any(not isinstance(raw_address.get(key), str) or not raw_address[key] for key in fields)
        ):
            self._invalid_attempt = True
            self._unreadable_attempt = attempted
            self.status = "Manager delivery record unavailable"
            return
        self.attempt = _Attempt(
            run, workspace, draft, identity, _Address(*(raw_address[key] for key in fields)),
        )
        self.status = "Manager delivery uncertain · Draft retained"

    def _idle_deferred(self) -> bool:
        return self._deferred and not self.has_state and self._work is None and self._paste is None

    def _same_account(self) -> bool:
        from .manager_drafts import account_scope

        if self._deferred:
            # Never attribute unbound text or an operation to whoever happens to sign in next.
            if not self._idle_deferred():
                self.__init__(self.run, None, defer_empty=True)
                return False
            try:
                self._scope = account_scope(self.run)
            except (OSError, ValueError):
                self.status = "Manager draft unavailable"
                return False
            self._deferred = False
            self.status = ""
            return True
        try:
            if self._scope is not None and account_scope(self.run) == self._scope:
                return True
        except (OSError, ValueError):
            self.status = "Manager draft unavailable"
        # Discard the previous account's in-memory projection, including pending sends.
        # Its durable copy and unsettled operation stay under their original scope.
        self.__init__(self.run, None)
        return False

    def sync_draft(self, state: Path, *, writing: bool = False) -> bool:
        from .manager_drafts import exchange

        if self._idle_deferred():
            if writing:
                return False
            # No shared draft is possible before the store exists. Recheck on each frame.
            try:
                (state / _SHARED_DRAFT_FOLDER).lstat()
            except FileNotFoundError:
                return False
            except OSError:
                self.status = "Manager draft unavailable"
                return False
        if (not self._same_account() and writing) or self._scope is None:
            return False
        if self._work is not None or self._invalid_attempt or self.attempt is not None or self._paste is not None:
            return False
        changed = self.text != self._shared_text
        if writing and not changed:
            return False
        try:
            revision = self._shared_revision or self._scope[:32]
            reply = exchange(state, self.run, revision=revision, text=self.text if changed else None)
        except (ValueError, OSError):
            self.status = "Manager draft unavailable"
            return False
        if reply["conflict"]:
            self.status = "Manager draft changed elsewhere · local draft kept"
            return False
        if reply["text"] != self.text and not self._same_account():
            return False
        self._shared_revision, self._shared_text = reply["revision"], reply["text"]
        if self.text == self._shared_text:
            return False
        self.text = self._shared_text
        self.caret = len(self.text)
        self._since = self._scanned
        self.status = ""
        return True

    def adopt_shared(self, client: Client) -> bool:
        """Take the draft another client left here. One the runtime already received is cleared,
        so a message whose acknowledgement was lost cannot be sent a second time."""
        from .manager_drafts import take_accepted

        if not self.sync_draft(client.state):
            return False
        try:
            accepted = take_accepted(client)
        except (OSError, ValueError):
            if not self._same_account():
                return False
            self.status = "Manager delivery uncertain · Draft retained"
            return True
        if not self._same_account():
            return False
        if accepted:
            self.sync_draft(client.state)
            self.status = "Manager input accepted"
        return True

    def snapshot(self):
        if not self._idle_deferred():
            self._same_account()
        return {
            **({"scope": self._scope} if self._scope else {}),
            "run": self.run, "active": self.active, "text": self.text, "caret": self.caret,
            "attempt": asdict(self.attempt) if self.attempt is not None else self._unreadable_attempt,
            "since": self._since,
            **({"shared_revision": self._shared_revision} if self._shared_revision and self.text == self._shared_text else {}),
        }

    @property
    def has_state(self):
        return self.active or bool(self.text) or self.attempt is not None or self._invalid_attempt

    @property
    def label(self):
        if self.attempt is not None:
            return f"To Manager · {self.attempt.address.model}"
        return "To Manager"

    def open(self, client, workspace, *, persistent=True):
        if client.viewer is not None or workspace is None or client.run != self.run:
            raise ValueError("Owner workspace required for Manager")
        if not persistent:
            raise ValueError("Manager requires a persistent composer view")
        if not self._same_account():
            raise ValueError("Manager draft unavailable")
        self.active = True

    def close(self):
        self.active = False
        self._paste = None

    def yield_to_approval(self):
        """An approval wants the keys: an empty Manager composer gives way; an unsent draft does not.

        The draft and its recipient are the owner's (qna3: Core's auto-approved `ls -la` proposal
        closed the composer, so the Atlas Manager draft vanished behind `To Core`). Esc still
        closes it, the draft retained, when the owner turns to the card. True when it closed.
        """
        if not self.active or self.text or self.attempt is not None or self._work is not None:
            return False
        self.close()
        return True

    def observe_accepted(self, timeline):
        """Clear the draft once Core records it as the owner's accepted Manager input, sent from
        this client or another one (qua3: the Mac sent it, and Rex kept showing it as
        `Manager draft retained`, one Enter from a duplicate). True when the draft or its notice cleared."""
        cleared = False
        fresh = []
        for event in reversed(timeline):  # only the events since the last frame
            if event["seq"] <= self._scanned:
                break
            fresh.append(event)
        for event in reversed(fresh):
            seq = event["seq"]
            self._scanned = max(self._scanned, seq)
            if (
                self.status == "Manager input accepted" and event["kind"] == "turn.finished"
                and event.get("run", self.run) == self.run and event["payload"].get("role") == "manager"
            ):
                self.status = ""
                cleared = True
            if (
                seq > self._since and self.text.strip() and self._work is None
                and (self.attempt is None or self.attempt.text == self.text)
                and _accepts(event, self.run, self.text)
            ):
                self.text, self.caret, self.attempt = "", 0, None
                self._target_notice = None
                self.status = "Manager input accepted"
                cleared = True
        return cleared

    def observe_profile(self, revision):
        """Expire a target refusal when the committed run profile changes."""
        if revision is None:
            return False
        self._profile_revision = revision
        if self._target_notice is None or self._target_notice[0] == revision:
            return False
        _, notice = self._target_notice
        self._target_notice = None
        if self.status != notice:
            return False
        self.status = "Manager draft retained" if self.text else ""
        return True

    def begin(self, client, workspace, submit, save, timeline):
        if (
            self._idle_deferred() or not self._same_account() or not self.active
            or not self.text.strip() or self._work is not None
        ):
            return
        if self._invalid_attempt:
            return
        if self.attempt is not None and str(workspace.resolve()) != self.attempt.workspace:
            self.status = "Manager workspace changed · Draft retained"
            return
        if self.attempt is not None and _committed(self.attempt, timeline):
            self._acknowledge(self.attempt)
            return
        self._target_notice = None
        self._request_revision = self._profile_revision
        self._retry = self.attempt is not None
        self._preparing = not self._retry
        if self.attempt is None:
            self._work = submit(_address, client, workspace)
            self.status = "Checking Manager target"
        else:
            save()
            self._work = submit(_send, client, workspace, self.attempt)
            self.status = "Sending to Manager"

    def advance(self, client, workspace, submit, save):
        if self._idle_deferred() or not self._same_account() or self._work is None or not self._work.done():
            return False
        work, self._work = self._work, None
        import sqlite3
        from subprocess import TimeoutExpired

        try:
            result = work.result()
        except (OSError, ValueError, KeyError, sqlite3.Error, TimeoutExpired) as error:
            code = str(error)
            words = _REFUSALS.get(code)
            if self._preparing or (words and not self._retry):
                self.attempt = None
                self.status = f"{words or 'Manager target unavailable'} · Draft retained"
                if code in _TARGET_REFUSALS and self._request_revision is not None:
                    self._target_notice = (self._request_revision, self.status)
                    self.observe_profile(self._profile_revision)
            else:
                self.status = "Manager delivery uncertain · Draft retained"
        else:
            if self._preparing:
                self.attempt = _Attempt(
                    self.run, str(workspace.resolve()), self.text, uuid4().hex, result,
                )
                self._preparing = False
                self.status = "Sending to Manager"
                save()
                self._work = submit(_send, client, workspace, self.attempt)
                return True
            self._acknowledge(self.attempt)
        save()
        return True

    def _acknowledge(self, attempt):
        if self.attempt is attempt:
            self.attempt = None
            if self.text == attempt.text:
                self.text = ""
                self.caret = 0
        self.status = "Manager input accepted"

    def edit(self, kind, stroke):
        """Own edits only while this composer is selected. Return True after a saved edit."""
        if not self._same_account() or self._invalid_attempt or self.attempt is not None or self._work is not None:
            return False
        before = self.text, self.caret
        if kind is InputEventKind.PASTE_MODE:
            if stroke:
                self._paste = PasteBuffer()
            elif self._paste is not None:
                from .companion.cli import MANAGER_INPUT_BYTES_MAX

                paste, self._paste = self._paste.take(), None
                if paste.overflow or paste.size > MANAGER_INPUT_BYTES_MAX:
                    self.status = "Manager draft exceeds the text limit"
                else:
                    self._insert(paste.text)
        elif kind is InputEventKind.PASTE_CANCEL:
            self._paste = None
            self.status = "Incomplete paste discarded"
        elif kind is InputEventKind.PASTE_TEXT:
            if self._paste is not None:
                self._paste.feed(stroke)
            else:
                self._insert(stroke)
        elif kind is InputEventKind.EDIT or kind is InputEventKind.KEY:
            key = stroke
            if isinstance(stroke, str) and len(stroke) == 1 and not is_composer_text(stroke):
                key = ord(stroke)
            if key in (curses.KEY_UP, curses.KEY_DOWN):
                self.caret, _ = composer_line_move(self.text, self.caret, -1 if key == curses.KEY_UP else 1)
            else:
                text, caret, handled = apply_composer_edit(self.text, self.caret, key)
                if handled:
                    self.text, self.caret = text, caret
                elif isinstance(key, str) and is_composer_text(key):
                    self._insert(key)
        if self.text != before[0]:
            self._since = self._scanned
        return (self.text, self.caret) != before

    def _insert(self, text):
        draft = self.text[:self.caret] + text + self.text[self.caret:]
        if not _valid_draft(draft):
            self.status = "Manager draft requires plain text within its byte limit"
            return
        self.text, self.caret = draft, self.caret + len(text)
        if self.status != "Manager delivery record unavailable":
            self.status = ""
