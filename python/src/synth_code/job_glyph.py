"""One runtime-owned Glyph producer and a separate producer file for the job."""

import fcntl
import json
import os
import re
import time
from uuid import NAMESPACE_URL, uuid4, uuid5

from .limits import LIMITS

_PROGRESS = re.compile(
    rb"(?:^|[\r\n ])(100|[0-9]{1,2})%\|[^\r\n]*?\|\s*([0-9]+)/([0-9]+)"
)


def job_run_id(identity: str) -> str:
    """The Glyph run assigned to a retained research job."""
    return str(uuid5(NAMESPACE_URL, "synth-code/job/" + identity))


class JobGlyph:
    def __init__(self, job):
        self.job = job
        self.root = job.directory / "glyph"
        self.run = job_run_id(job.identity)
        self.producer = str(uuid5(NAMESPACE_URL, self.run + "/runtime"))
        self.epoch = str(uuid4())
        self.attempt = str(uuid5(NAMESPACE_URL, self.run + "/attempt"))
        self.request = str(uuid5(NAMESPACE_URL, self.run + "/request"))
        self.child_file = self._file(str(uuid4()), str(uuid4()))
        self.stream = self._file(self.producer, self.epoch).open("xb", buffering=0)
        fcntl.flock(self.stream, fcntl.LOCK_EX)
        self.seq = 0
        self.tail = b""
        self.output_omitted_bytes = 0
        self.published_progress = None
        self.progress = None
        self.next_heartbeat = time.monotonic() + 5

    def _file(self, producer, epoch):
        directory = self.root / "producers" / producer
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        return directory / (epoch + ".ndjson")

    def environment(self):
        return os.environ | {
            "GLYPH_RUN_DIR": str(self.root),
            "GLYPH_RUN_ID": self.run,
            "GLYPH_FILE": str(self.child_file),
        }

    def emit(self, subject, kind, body, *, observed=False):
        event = {
            "schema": "synth.trace-stream-event.v2",
            "run_id": self.run,
            "event_id": str(uuid4()),
            "producer_id": self.producer,
            "epoch": self.epoch,
            "subject": subject,
            "seq": self.seq,
            "cause": None,
            "kind": kind,
            "body": body,
            "delivery": "observational" if observed else "authoritative",
        }
        data = (
            json.dumps(event, separators=(",", ":"), allow_nan=False).encode() + b"\n"
        )
        if self.stream.write(data) != len(data):
            raise OSError("Incomplete research job Glyph record")
        if not observed:
            os.fsync(self.stream.fileno())
        self.seq += 1

    def started(self, operation):
        self.emit(self.run, "run", {"operation": operation})
        self.emit(self.request, "request", {"operation": "expand"})
        self.emit(self.attempt, "attempt", {"request": self.request})

    def output(self, data):
        window = self.tail + data
        for match in _PROGRESS.finditer(window):
            if len(match[2]) > 18 or len(match[3]) > 18:
                continue
            done, total = int(match[2]), int(match[3])
            if not 0 <= done <= total or not total:
                continue
            if self.progress and total == self.progress["total"] and done < self.progress["completed"]:
                continue
            self.progress = {"completed": done, "total": total}
        self.tail = window[-LIMITS.job_glyph_tail_bytes:]
        # paginate, flagged: bytes older than the window are counted, never dropped silently.
        self.output_omitted_bytes += len(window) - len(self.tail)

    def heartbeat(self, *, final=False):
        if not final and time.monotonic() < self.next_heartbeat:
            return
        self.next_heartbeat = time.monotonic() + 5
        if self.progress != self.published_progress:
            self.job.write("glyph-progress", self.progress)
            self.published_progress = self.progress
        tail = "".join(
            c
            for c in self.tail.decode("utf-8", "replace")
            if c.isprintable() or c == "\n"
        )
        self.emit(
            self.attempt,
            "synth-code:job_status",
            {
                "output_tail": tail,
                "output_truncated": self.output_omitted_bytes > 0,
                "output_omitted_bytes": self.output_omitted_bytes,
                "progress": self.progress,
                "observed_at_ns": time.time_ns(),
            },
            observed=True,
        )

    def finished(self, state, code):
        self.heartbeat(final=True)
        self.emit(
            self.attempt,
            "finish",
            {
                "termination": {"succeeded": "completed", "stopped": "cancelled"}.get(
                    state, "error"
                ),
                "state": state,
                "exit_code": code,
            },
        )
