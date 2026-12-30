"""What the commands of a job reached and what they were refused, by host and never by content (SUB-1525).

Each host with its result is one line of `egress.jsonl` in the job's folder, written before the connection is
made. No line means no connection.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Final

from .egress_refusal import EgressFault, EgressRefused
from .limits import LIMITS

__all__ = ("OPENED", "RECORD", "EgressRecord")

RECORD: Final = "egress.jsonl"
OPENED: Final = "opened"


class EgressRecord:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._seen: dict[tuple[str, int, str], EgressRefused | None] = {}

    def opened(self, host: str, port: int) -> None:
        """Raises EgressRefused when the line cannot be written."""
        self._note(host, port, OPENED, None)

    def refused(self, refusal: EgressRefused) -> None:
        if refusal.host and refusal.fault is not EgressFault.RECORD_FAILED:
            self._note(refusal.host, refusal.port, refusal.fault.value, refusal)

    def refusals(self) -> tuple[EgressRefused, ...]:
        with self._lock:
            return tuple(refusal for refusal in self._seen.values() if refusal is not None)

    def _note(self, host: str, port: int, result: str, refusal: EgressRefused | None) -> None:
        key = (host, port, result)
        with self._lock:
            if key in self._seen:
                return
            line = json.dumps({"at_ms": time.time_ns() // 1_000_000, "host": host, "port": port, "result": result})
            try:
                if len(self._seen) >= LIMITS.egress_record_lines_max:
                    raise OSError("egress_record_full")
                flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
                descriptor = os.open(self._path, flags, 0o600)
                try:
                    os.write(descriptor, f"{line}\n".encode())
                finally:
                    os.close(descriptor)
            except OSError as error:
                raise EgressRefused(EgressFault.RECORD_FAILED, host, port) from error
            self._seen[key] = refusal
