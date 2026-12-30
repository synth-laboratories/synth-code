"""One reviewed text attachment bundle on the owner's private desktop pipe.

Frames fit the existing transport. Only a subsequent Core send can consume the
bundle, after the usual account, epoch, binding and operation checks.
"""

from __future__ import annotations

import base64
import hashlib
import re
import threading
import time
from dataclasses import dataclass

FRAME_BYTES = 24 * 1024
BUNDLE_BYTES = 192 * 1024
LIFETIME_SECONDS = 120


@dataclass(frozen=True)
class Transfer:
    run: str
    epoch: str
    operation: str
    digest: str
    total: int


class DesktopAttachments:
    """No paths, files or persistent cache. A fresh transfer replaces the old one."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: Transfer | None = None
        self._body = bytearray()
        self._deadline = 0.0

    def stage(self, run: str, args: dict) -> dict:
        if set(args) != {"epoch", "operation", "digest", "total", "offset", "data"}:
            raise ValueError("invalid_attachment_frame")
        frame = Transfer(run, args["epoch"], args["operation"], args["digest"], args["total"])
        offset, data = args["offset"], args["data"]
        if (
            not isinstance(frame.operation, str) or not re.fullmatch("[0-9a-f]{32}", frame.operation)
            or not isinstance(frame.digest, str) or not re.fullmatch("[0-9a-f]{64}", frame.digest)
            or type(frame.total) is not int or not 0 < frame.total <= BUNDLE_BYTES
            or type(offset) is not int or not 0 <= offset < frame.total or offset % FRAME_BYTES
            or not isinstance(data, str) or len(data) > 4 * (FRAME_BYTES // 3)
        ):
            raise ValueError("invalid_attachment_frame")
        block = base64.b64decode(data, validate=True)
        if len(block) != min(FRAME_BYTES, frame.total - offset):
            raise ValueError("invalid_attachment_frame")
        with self._lock:
            now = time.monotonic()
            if offset == 0:
                self._active = frame
                self._body.clear()
                self._deadline = now + LIFETIME_SECONDS
            if self._active != frame or now >= self._deadline or offset != len(self._body):
                raise ValueError("attachment_changed")
            self._body.extend(block)
            return {"received": len(self._body), "operation": frame.operation}

    def consume(self, run: str, epoch: str, operation: str, digest: str) -> str:
        with self._lock:
            frame = self._active
            if frame is None or frame != Transfer(run, epoch, operation, digest, len(self._body)):
                raise ValueError("attachment_incomplete")
            self._active = None
            body, self._body = self._body, bytearray()
            if time.monotonic() >= self._deadline or hashlib.sha256(body).hexdigest() != digest:
                raise ValueError("attachment_changed")
        text = body.decode("utf-8")
        if "\0" in text or not text.startswith("\n\nAttachment · "):
            raise ValueError("invalid_attachment_text")
        return text
