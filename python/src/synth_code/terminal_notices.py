"""Desktop delivery for new durable terminal notices."""

from __future__ import annotations

import os
from collections import deque
from typing import TextIO

from .job_tray import job_notice
from .limits import LIMITS
from .omission import clip_chars
from .turn_status import NEEDS_YOU

__all__ = ["DesktopNotices"]

_APPROVAL_EVENTS = frozenset({"approval.requested", "effect.proposed"})
_PROGRAMS = frozenset({"rex", "iTerm.app", "WezTerm", "ghostty", "kitty"})
_RECENT_NOTICES = LIMITS.notice_dedupe_entries


class DesktopNotices:
    def __init__(self, stream: TextIO) -> None:
        self.stream = stream
        self.enabled = stream.isatty() and os.environ.get("TERM_PROGRAM") in _PROGRAMS
        self._cursor = 0
        self._seen: deque[tuple[str, str]] = deque(maxlen=_RECENT_NOTICES)

    def observe(self, event, *, online: bool) -> None:
        if not self.enabled or event["seq"] <= self._cursor:
            return
        self._cursor = event["seq"]
        if not online:
            return
        if event["kind"] in _APPROVAL_EVENTS:
            payload = event["payload"]
            identity = payload.get("effect")
            if event["kind"] == "approval.requested":
                identity = f"{payload.get('id')}:{payload.get('request')}"
            title = NEEDS_YOU
            key = ("approval", identity) if isinstance(identity, str) else None
        elif event["kind"] == "source.fact" and (row := job_notice(event)) is not None:
            title = row.summary
            key = (row.identity, row.state)
        else:
            return
        if key is not None:
            if key in self._seen:
                return
            self._seen.append(key)
        title = clip_chars("".join(char for char in title if char.isprintable()), LIMITS.notice_title_chars)
        self.stream.write(f"\x1b]9;{title}\x1b\\")
        self.stream.flush()
