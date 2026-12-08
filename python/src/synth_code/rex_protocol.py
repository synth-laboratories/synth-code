"""Publish changed job records to the Rex terminal hosting this TUI."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import sys
import time

from .limits import LIMITS

_SEGMENT = re.compile(r"[A-Za-z0-9_.+-]{1,32}")
_STATES = {"idle", "working", "blocked", "done", "error", "clear"}


def _text(value, maximum):
    raw = value.encode("utf-8")
    if len(raw) > maximum or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
        raise ValueError("Invalid Rex terminal text")
    return base64.b64encode(raw).decode("ascii")


def status(state, identity=None, *, title=None, progress=None, permission=False):
    if state not in _STATES:
        raise ValueError("Invalid Rex state")
    fields = [f"state={state}", "app=synth-code"]
    if identity is not None:
        parts = identity.split("/")
        if (
            len(identity) > 128
            or len(parts) > 8
            or not all(_SEGMENT.fullmatch(p) for p in parts)
        ):
            raise ValueError("Invalid Rex record id")
        fields.append(f"id={identity}")
    if title is not None:
        fields.append("title=" + _text(title, 192))
    if progress is not None:
        if type(progress) is not int or not 0 <= progress <= 100:
            raise ValueError("Invalid Rex progress")
        fields.append(f"progress={progress}")
    if permission and state == "blocked":
        fields.append("kind=permission")
    return "\x1b]7501;" + ":".join(fields) + "\x1b\\"


def resume(argv, token, pid, timestamp):
    if (
        not isinstance(token, str)
        or not token
        or not isinstance(argv, (tuple, list))
        or not 1 <= len(argv) <= LIMITS.rex_resume_argv_max
        or not all(isinstance(arg, str) for arg in argv)
        or not argv[0]
        or type(pid) is not int
        or not 0 < pid < 2**31
        or type(timestamp) is not int
        or not 0 < timestamp < 2**63
    ):
        raise ValueError("Invalid Rex resume request")
    body = f"pid={pid}:time={timestamp}:argv=" + ",".join(
        _text(arg, 2048) for arg in argv
    )
    mac = hashlib.sha256((body + ":" + token).encode()).hexdigest()
    report = f"\x1b]7577;{body}:mac={mac}\x1b\\"
    if len(report) > 2048:
        raise ValueError("Rex resume command exceeds protocol limit")
    return report


def _record_id(plugin, source):
    if not _SEGMENT.fullmatch(source):
        source = hashlib.sha256(source.encode()).hexdigest()[:32]
    return f"{plugin}/{source}"


def resume_run_args(run):
    # Rex preview.25 trusts identifiers and UUIDs. Preserve the readable form
    # for both, and encode other supported labels as two bounded identifiers.
    if "-" not in run or re.fullmatch(
        r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", run
    ):
        return ["--run", run]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", run):
        raise ValueError("Invalid Rex resume run")
    return [
        "--rex-run-hex",
        "r" + run[:48].encode().hex(),
        "r" + run[48:].encode().hex(),
    ]


def decode_resume_run(parts):
    if not all(re.fullmatch(r"r(?:[a-f0-9]{2}){0,48}", part) for part in parts):
        raise ValueError("Invalid Rex resume run")
    run = bytes.fromhex("".join(part[1:] for part in parts)).decode("ascii")
    if resume_run_args(run) != ["--rex-run-hex", *parts]:
        raise ValueError("Invalid Rex resume run")
    return run


class ProgramStatus:
    def __init__(self, stream):
        self.stream = stream
        self.previous = {}

    @classmethod
    def connect(cls, client):
        if (
            sys.platform != "darwin"
            or os.environ.get("TERM_PROGRAM") != "rex"
            or not os.environ.get("REX_BLOCK")
            or not sys.stdout.isatty()
        ):
            return None
        feed = cls(sys.stdout)
        token = os.environ.get("OSC7577_TOKEN")
        if token:
            try:
                argv = [
                    "synth-code",
                    "--state",
                    str(client.state.resolve()),
                    *resume_run_args(client.run),
                    "attach",
                ]
                report = resume(argv, token, os.getpid(), int(time.time()))
            except ValueError:
                pass  # An unrepresentable path must still allow the TUI to open.
            else:
                feed.stream.write(report)
                feed.stream.flush()
        return feed

    def update(self, sources, blocked):
        current = {}
        for name, source in sources.items():
            if not source.pack.launch_receipts:
                continue
            data = source.fact | source.live
            phase = str(data.get("status", "")).lower()
            if phase in {
                "",
                "idle",
                "completed",
                "finished",
                "succeeded",
                "cancelled",
                "stopped",
                "done",
            }:
                continue
            state = {
                "failed": "error",
                "error": "error",
                "timed_out": "error",
                "launch_failed": "error",
                "in_doubt": "blocked",
                "blocked": "blocked",
            }.get(phase, "working")
            done, total = data.get("completed"), data.get("total")
            if source.pack.manifest.id == "glyph":
                done, total = data.get("ended"), data.get("planned")
            progress = None
            if (
                type(done) is int
                and type(total) is int
                and 0 <= done <= total
                and total
            ):
                progress = 100 * done // total
            identity = _record_id(source.pack.manifest.id, name)
            current[identity] = status(state, identity, progress=progress)
        root = "blocked" if blocked else "working" if current else "idle"
        current[None] = status(root, permission=blocked)
        changes = [
            status("clear", key) for key in self.previous.keys() - current.keys()
        ]
        changes.extend(
            report
            for key, report in current.items()
            if self.previous.get(key) != report
        )
        if changes:
            self.stream.write("".join(changes))
            self.stream.flush()
        self.previous = current
