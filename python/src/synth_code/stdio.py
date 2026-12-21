"""Interactive JSONL requests. Correlated frames may complete out of order."""

import json
from concurrent.futures import ThreadPoolExecutor
from subprocess import TimeoutExpired
from threading import Lock

from .client import Rejected
from .limits import LIMITS

MAX_FRAME = LIMITS.stdio_frame_bytes_max
MAX_PENDING = LIMITS.stdio_pending_max


def serve(client, source, sink):
    lock = Lock()
    pending = set()

    def emit(reply):
        sink.write(json.dumps(reply) + "\n")
        sink.flush()

    def execute(request_id, command):
        try:
            result = client.send(
                command["op"], **{k: v for k, v in command.items() if k != "op"}
            )
            reply = {"ok": True, "result": result}
        except Rejected as exc:
            reply = {"ok": False, "error": str(exc)}
            if isinstance(exc.refusal, dict):
                reply["refusal"] = exc.refusal
        except (ValueError, TypeError, OSError, TimeoutExpired) as exc:
            reply = {"ok": False, "error": str(exc)}
        with lock:
            if request_id is not None:
                reply["id"] = request_id
                pending.remove(request_id)
            emit(reply)

    with ThreadPoolExecutor(max_workers=MAX_PENDING) as workers:
        while line := source.readline(MAX_FRAME + 1):
            request_id = None
            try:
                if len(line) > MAX_FRAME:
                    while line and not line.endswith(b"\n"):
                        line = source.readline(MAX_FRAME + 1)
                    raise ValueError("Protocol frame too large")
                frame = json.loads(line)
                if not isinstance(frame, dict):
                    raise TypeError("Expected a protocol object")
                if "id" in frame:
                    identity = frame["id"]
                    if not isinstance(identity, str) or not 1 <= len(identity) <= LIMITS.stdio_request_id_chars_max:
                        raise ValueError("Invalid request ID")
                    request_id = identity
                if (
                    frame.get("run") != client.run
                    or frame.get("version") != client.version
                ):
                    raise ValueError("Stdio frame differs from attached run or version")
                command = frame.get("command")
                if not isinstance(command, dict) or not isinstance(
                    command.get("op"), str
                ):
                    raise TypeError("Expected a protocol command")
                if request_id is None:
                    execute(None, command)
                    continue
                with lock:
                    if request_id in pending:
                        raise ValueError("Request ID already in flight")
                    if len(pending) >= MAX_PENDING:
                        raise ValueError("Too many requests in flight")
                    pending.add(request_id)
                workers.submit(execute, request_id, command)
            except (TypeError, ValueError) as exc:
                error = {"ok": False, "error": str(exc)}
                if request_id is not None:
                    error["id"] = request_id
                with lock:
                    emit(error)
