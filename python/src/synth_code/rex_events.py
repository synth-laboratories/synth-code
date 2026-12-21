"""Follow process, port and completion events from one custodied Rex job."""

import json
import os
import subprocess

from .limits import LIMITS
from .rex_protocol import OSC7577_TOKEN_ENV

_LIMIT = LIMITS.rex_events_line_bytes_max


def observation(row, session, block):
    envelope = row.get("payload", {})
    if row.get("type") != "session_event" or envelope.get("session_id") != session:
        return None
    event = envelope.get("event", {})
    body = event.get("payload", {})
    if body.get("block_id") != block:
        return None
    if event.get("type") == "block_closed":
        return {"event": "block_closed"}
    if (
        event.get("type") != "block_event"
        or body.get("creator_name") != "com.superlogical.terminal"
    ):
        return None
    name, payload = body.get("name"), body.get("payload", {})
    if name == "child_exited":
        return {"event": name, "exit_code": payload.get("exit_code")}
    if name == "process_changed":
        front = payload.get("foreground") or {}
        return {
            "event": name,
            "foreground": {key: front.get(key) for key in ("pid", "name", "cwd")},
        }
    if name == "ports_changed":
        return {"event": name, "ports": payload.get("ports", [])}
    return None


def _connected(row, session, process_id):
    envelope = row.get("payload", {})
    event = envelope.get("event", {})
    return (
        row.get("type") == "session_event"
        and envelope.get("session_id") == session
        and event.get("type") == "client_connected"
        and event.get("payload", {}).get("principal", {}).get("pid") == process_id
    )


def _settled(job):
    result = job.read("result")
    if result is None:
        return None
    return {
        "event": "job_settled",
        "exit_code": result["exit_code"],
        "state": result["state"],
    }


def follow(job, session, block):
    # A reconnect can occur after the terminal's last event.
    if (settled := _settled(job)) is not None:
        yield settled
        return
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"REX_SERVER", "REX_BLOCK", OSC7577_TOKEN_ENV}
    }
    with subprocess.Popen(
        ["rex", "--autostart=false", "events", "--json", "-s", session],
        stdout=subprocess.PIPE,
        env=env,
    ) as process:
        try:
            while line := process.stdout.readline(_LIMIT + 1):
                if len(line) > _LIMIT:
                    raise ValueError("Rex event exceeded its byte limit")
                event = json.loads(line)
                if _connected(event, session, process.pid):
                    if (settled := _settled(job)) is not None:
                        yield settled
                        return
                    yield {"event": "subscribed"}
                    continue
                row = observation(event, session, block)
                if row is not None:
                    yield row
                    if row["event"] in {"child_exited", "block_closed"}:
                        return
            if (settled := _settled(job)) is not None:
                yield settled
                return
            raise ValueError("Rex event subscription disconnected")
        finally:
            process.terminate()
            try:
                process.wait(timeout=LIMITS.rex_events_exit_seconds)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=LIMITS.rex_events_exit_seconds)
