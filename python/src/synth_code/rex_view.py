"""Open a specific saved event in an explicitly selected Rex pane, without shell injection."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from threading import Event
from typing import Any

from .history import events
from .limits import LIMITS
from .rex_panel_count import remember_panel
from .view_intent import ViewIntent


def show(client, seq, session, block):
    if not session.startswith("session:") or not block.startswith("block:"):
        raise ValueError("Explicit Rex session and pane IDs are required")
    event = next(events(client, after=seq - 1, until=seq), None)
    if event is None:
        raise ValueError("Unknown source cursor")
    cli = Path(sys.executable).parent / "synth-code"
    result = subprocess.check_output(
        [
            "rex",
            "split",
            "-s",
            session,
            "-b",
            block,
            "--json",
            "--focus=false",
            "--shell",
            "none",
            "--",
            str(cli),
            "--state",
            str(client.state.resolve()),
            "--run",
            client.run,
            "attach",
            "--event",
            str(seq),
        ],
        text=True,
        timeout=LIMITS.rex_view_attach_timeout_seconds,
    )
    viewer = json.loads(result)
    for child in viewer["block_ids"]:
        remember_panel(client, session, child)
    return {
        "run": client.run,
        "seq": seq,
        "session": session,
        "anchor": block,
        "viewer": viewer,
    }


def float_tool(client, sequence: int, block: str) -> str:
    """Open a read-only tool stream beside its validated Rex anchor and float it."""
    from .rex_lua import _scope

    if client.viewer is not None:
        raise RexJobRefused("rex_tool_output_not_owned", "float_tool")
    _tool_start(client, sequence)
    anchor = _native_job_runner(block)("anchor", client.state)
    session, block = _scope(anchor["session_id"], block)
    if anchor["block_id"] != block:
        raise RexJobRefused("rex_tool_anchor_mismatch", "float_tool")
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"REX_SERVER", "REX_BLOCK"}
    }
    reply = _rex_output(
        [
            "split",
            "-s",
            session,
            "-b",
            block,
            "--json",
            "--focus=false",
            "--keep-open",
            "--label",
            "Tool output",
            "--shell",
            "none",
            "--",
            sys.executable,
            "-m",
            "synth_code.rex_view",
            str(client.state.resolve()),
            client.run,
            str(client.version),
            str(sequence),
        ],
        environment,
        stage="split_tool",
    )
    blocks = reply.get("block_ids")
    if not isinstance(blocks, list) or len(blocks) != 1:
        raise RexJobRefused("rex_tool_split_in_doubt", "split_tool")
    _, viewer_block = _scope(session, blocks[0])
    remember_panel(client, session, viewer_block)
    _rex_output(
        [
            "api",
            "call",
            "-s",
            session,
            "session.float_block",
            json.dumps({"block_id": viewer_block, "bounds": [0.1, 0.1, 0.8, 0.8]}),
        ],
        environment,
        stage="float_tool",
    )
    return viewer_block


def _rex_output(argv, environment, *, stage):
    try:
        result = subprocess.run(
            ["rex", "--autostart=false", *argv],
            env=environment,
            capture_output=True,
            timeout=LIMITS.rex_view_cli_timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise RexJobRefused("rex_tool_outcome_in_doubt", stage) from error
    except OSError as error:
        raise RexJobRefused("rex_tool_rex_unavailable", stage) from error
    if result.returncode:
        raise RexJobRefused("rex_tool_request_refused", stage)
    try:
        reply = json.loads(result.stdout)
    except ValueError as error:
        raise RexJobRefused("rex_tool_reply_in_doubt", stage) from error
    if not isinstance(reply, dict):
        raise RexJobRefused("rex_tool_reply_in_doubt", stage)
    return reply


def _tool_start(client, sequence: int):
    event = client.event(sequence)
    if event["kind"] != "tool.started" or not event["turn"]:
        raise RexJobRefused("rex_tool_start_required", "follow_tool")
    return event


def follow_tool(client, sequence: int, stream) -> None:
    """Read one recorded tool's live tail and settle on its durable receipt."""
    from .tool_follow import ToolRecords
    from .transcript_frames import LiveTranscript
    from .view import sanitize_text

    start = _tool_start(client, sequence)
    key = start["turn"], start["payload"]["tool_id"]
    transcript = LiveTranscript()
    journal = [start]
    cursor = sequence
    previous = ""
    notice = ""
    finished = False
    wake = Event()
    with client.subscribe(sequence, wake=wake.set) as subscription:
        while not finished:
            wake.clear()
            for frame in subscription.drain():
                kind = frame["type"]
                if kind == "refused":
                    raise RexJobRefused(
                        "rex_tool_follow_refused", "follow_tool"
                    ) from frame["error"]
                if kind in {"disconnected", "resyncing"}:
                    transcript.reset()
                    notice = "Reconnecting to journal"
                if kind == "caught_up":
                    notice = ""
                if kind == "event":
                    event = frame["event"]
                    cursor = event["seq"]
                    if event["turn"] == key[0] and (
                        event["kind"] == "turn.finished"
                        or (
                            event["kind"] == "tool.finished"
                            and event["payload"]["tool_id"] == key[1]
                        )
                    ):
                        journal.append(event)
                        transcript.commit(event)
                        finished = True
                        break
                if kind == "live":
                    live = frame["frame"]
                    if live.get("turn") == key[0]:
                        transcript.observe(live, cursor)
            text = ToolRecords(journal, (key,)).text(transcript.tools, details=False)
            if finished and journal[-1]["kind"] == "turn.finished":
                notice = "Tool receipt unavailable"
            if notice:
                text += "\n" + notice
            text = "".join(
                c for c in sanitize_text(text) if c.isprintable() or c == "\n"
            )
            if text != previous:
                previous = text
                stream.write(("\x1b[2J\x1b[H" if stream.isatty() else "") + text + "\n")
                stream.flush()
            if not finished:
                # The pane emits at most one observational repaint per quarter second.
                # Waiting on the event preserves idle sleep while the next batch coalesces.
                wake.wait()
                wake.clear()
                from time import sleep

                sleep(0.25)


def custody(client, action, effect_id, **binding):
    """Route every managed source-view split through native effect custody."""
    if action not in {"open", "lookup", "close"}:
        raise ValueError("Unknown Rex view action")
    return client.send(f"rex_{action}_view", effect_id=effect_id, **binding)


def record_view_intent(
    client,
    raw_intent: ViewIntent | Mapping[str, Any],
    *,
    panel_id: str,
    approval_digest: str | None = None,
) -> dict[str, Any]:
    """Validate a hosted ``ViewIntent`` and record it via ``glyph.view_intent.record``."""
    if client.viewer is not None:
        raise RexJobRefused("rex_view_intent_not_owned", "record_view_intent")
    intent = raw_intent if isinstance(raw_intent, ViewIntent) else ViewIntent.from_dict(raw_intent)
    body: dict[str, Any] = {
        "schema": intent.schema,
        "intent_id": intent.intent_id,
        "idempotency_key": intent.idempotency_key,
        "action": intent.action.value,
        "panel_id": panel_id,
        "run_id": client.run,
        "source_revision": intent.source_revision,
        "payload": dict(intent.payload),
    }
    if approval_digest is not None:
        body["approval_digest"] = approval_digest
    return client.send("glyph.view_intent.record", **body)


def resolve_view_intent(
    client,
    *,
    intent_id: str,
    idempotency_key: str,
    action: str,
    panel_id: str,
    outcome: str,
    refusal_code: str | None = None,
    approval_digest: str | None = None,
    approval_seq: int | None = None,
    receipt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Record a terminal ``glyph.view_intent.resolve`` custody transition for ``client.run``."""
    if client.viewer is not None:
        raise RexJobRefused("rex_view_intent_not_owned", "resolve_view_intent")
    body: dict[str, Any] = {
        "intent_id": intent_id,
        "idempotency_key": idempotency_key,
        "action": action,
        "panel_id": panel_id,
        "run_id": client.run,
        "outcome": outcome,
        "receipt": {} if receipt is None else dict(receipt),
    }
    if refusal_code is not None:
        body["refusal_code"] = refusal_code
    if approval_digest is not None:
        body["approval_digest"] = approval_digest
    if approval_seq is not None:
        body["approval_seq"] = approval_seq
    return client.send("glyph.view_intent.resolve", **body)


class RexJobRefused(ValueError):
    """A typed refusal from the Rex research job custody boundary."""

    def __init__(self, code: str, stage: str, *, cause: str | None = None):
        super().__init__(f"{stage}: {code}")
        self.cause = cause
        self.code = code
        self.stage = stage

    def payload(self) -> dict:
        payload = {"service": "rex", "stage": self.stage, "code": self.code}
        if self.cause is not None:
            payload["cause"] = self.cause
        return payload


def job_action(
    client,
    workspace: Path,
    *,
    action: str,
    operation: str | None = None,
    anchor_block: str | None = None,
    session_id: str | None = None,
    **arguments,
):
    from uuid import uuid4

    from .research_job_cli import _require_workspace
    from .research_jobs import Job, Runner

    if client.viewer is not None:
        raise RexJobRefused("rex_job_not_owned", action)
    if sys.platform != "darwin":
        raise RexJobRefused("rex_job_unavailable", action)
    _require_workspace(client, workspace)
    native = _native_job_runner(anchor_block)
    anchor = native("anchor", client.state)
    if session_id is not None and (
        anchor_block is None or anchor["session_id"] != session_id
    ):
        raise RexJobRefused("rex_job_not_owned", action)
    if action == "list":
        return _list_jobs(client, workspace, anchor)
    job = Job(client.state, client.run, workspace, operation)
    if action in {"launch", "harbor", "modal-logs"}:
        turn, tool = arguments.get("turn"), arguments.get("tool_id")
        if (turn is None) != (tool is None):
            raise ValueError("Job pins require both --turn and --tool-id")

        def dispatch(owned: Job):
            intent = owned.read("rex-intent")
            if intent is not None and (
                intent["anchor"]["session_id"] != anchor["session_id"]
                or intent["anchor"]["host_id"] != anchor["host_id"]
            ):
                raise RexJobRefused("rex_job_not_owned", action)
            if owned.read("rex-block") is not None:
                return
            if intent is None:
                owned.write(
                    "rex-intent",
                    {"anchor": anchor, "label": f"synth-job-{uuid4().hex}"},
                )
                receipt = native("launch", owned.directory, sys.executable)
            else:
                # A retained intent without a receipt may already have created a
                # terminal. Never resend creation after an ambiguous transport.
                try:
                    receipt = native("lookup", owned.directory)
                except RexJobRefused as error:
                    if error.code != "rex_job_not_owned":
                        raise
                    raise RexJobRefused("rex_job_in_doubt", action) from error
            owned.write("rex-block", receipt)

        match action:
            case "launch":
                runner, argv = Runner.LOCAL, arguments["argv"]
            case "harbor":
                runner, argv = Runner.HARBOR, (arguments["task"], arguments["agent"])
            case "modal-logs":
                tail = arguments.get("tail")
                mode = (
                    "follow"
                    if arguments.get("follow")
                    else str(100 if tail is None else tail)
                )
                runner, argv = Runner.MODAL_LOGS, (mode,)
        from .research_job_feed import start

        status = job.launch(
            runner,
            tuple(argv),
            timeout_seconds=arguments["timeout_seconds"],
            rex_dispatch=dispatch,
        )
        start(client, job, turn, tool)
        return status
    job.read_request()
    if job.read("rex-block") is None:
        raise RexJobRefused("rex_job_binding_invalid", action)
    if action in {"pull", "events"}:
        from .rex_events import follow

        retained = job.read("rex-block")
        located = native("lookup", job.directory)
        if retained != located or located["session_id"] != anchor["session_id"]:
            raise RexJobRefused("rex_job_not_owned", action)
        if action == "pull":
            from .rex_artifacts import pull

            return pull(
                job,
                located["session_id"],
                arguments["artifact"],
                arguments["destination"],
            )
        for row in follow(job, located["session_id"], located["block_id"]):
            print(json.dumps(row), flush=True)
        return None
    return native(action, job.directory)


def _list_jobs(client, workspace: Path, anchor: dict) -> dict:
    """List owned jobs; one unreadable job directory becomes a typed error row."""
    jobs = []
    errors = []
    for directory in sorted((client.state / "research-jobs").glob("*")):
        if not (directory / "rex-block.json").is_file():
            continue
        try:
            row = _job_row(client, workspace, anchor, directory)
        except RexJobRefused as refusal:
            errors.append({"directory": directory.name, **refusal.payload()})
            continue
        if row is not None:
            jobs.append(row)
    return {"jobs": sorted(jobs, key=lambda job: job["operation"]), "errors": errors}


def _job_row(client, workspace: Path, anchor: dict, directory: Path) -> dict | None:
    from .research_jobs import Job

    try:
        request = json.loads((directory / "request.json").read_bytes())
        if (
            request["run"] != client.run
            or Path(request["workspace"]) != workspace.resolve()
        ):
            return None
        job = Job(client.state, client.run, workspace, request["operation"])
        if directory.resolve() != job.directory:
            raise RexJobRefused("rex_job_binding_invalid", "list")
        block = job.read("rex-block")
        if block["session_id"] != anchor["session_id"]:
            return None
        status = job.status()
        return {
            "operation": status["operation"],
            "job": status["job"],
            "state": status["state"],
            **block,
        }
    except RexJobRefused:
        raise
    # The on-disk job record is untrusted input: any decode fault is a row refusal.
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RexJobRefused(
            "rex_job_record_invalid", "list", cause=type(error).__name__
        ) from error


def _native_job_runner(anchor_block: str | None):
    from .native import NativeRuntimeRefused, installed_runtime

    try:
        runtime = installed_runtime()
    except NativeRuntimeRefused as error:
        raise RexJobRefused(error.code, "runtime") from error
    return _job_runner(runtime.path, anchor_block)


# Refusal codes are closed snake_case identifiers, never free text.
_REFUSAL_CODE_MAX = LIMITS.rex_refusal_code_chars_max


def _refusal_code(receipt: object, action: str) -> str:
    """Read ``error.code`` from a failed native reply, or refuse the reply as invalid."""
    error = receipt.get("error") if isinstance(receipt, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    if not isinstance(code, str) or not 0 < len(code) <= _REFUSAL_CODE_MAX:
        raise RexJobRefused("rex_job_reply_invalid", action, cause="refusal_shape")
    return code


def _job_runner(runtime_path: str | Path, anchor_block: str | None):
    environment = os.environ.copy()
    if anchor_block is not None:
        environment["REX_BLOCK"] = anchor_block

    def run(action: str, directory: Path, *arguments: str):
        command = [runtime_path, "rex-job", action, directory, *arguments]
        try:
            if action in {"tunnel", "remote-tunnel"}:
                result = subprocess.run(command, env=environment, check=False)
                if result.returncode:
                    raise SystemExit(result.returncode)
                return None
            result = subprocess.run(
                command, capture_output=True, env=environment, check=False, timeout=LIMITS.rex_view_job_action_timeout_seconds
            )
        except subprocess.TimeoutExpired as error:
            raise RexJobRefused("rex_job_in_doubt", action) from error
        except OSError as error:
            raise RexJobRefused("rex_job_unavailable", action) from error
        try:
            receipt = json.loads(result.stdout)
        except ValueError as error:
            raise RexJobRefused("rex_job_reply_invalid", action) from error
        if result.returncode:
            raise RexJobRefused(_refusal_code(receipt, action), action)
        return receipt

    return run


def _follow_main() -> int:
    import argparse

    from .client import Client

    parser = argparse.ArgumentParser(prog="Synth Code tool output")
    parser.add_argument("state", type=Path)
    parser.add_argument("run")
    parser.add_argument("version", type=int)
    parser.add_argument("sequence", type=int)
    args = parser.parse_args()
    try:
        with Client(args.state, args.run, args.version) as client:
            follow_tool(client, args.sequence, sys.stdout)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Tool output unavailable: {error}\n")
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(_follow_main())
