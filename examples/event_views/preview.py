"""Offline managed view comparison. Run from the checkout with PYTHONPATH=python."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from synth_code.plugin_sdk import EventConsumer, EventLedger, EventScope, board_events


def preview() -> dict:
    root = Path(__file__).resolve().parent
    with TemporaryDirectory(prefix="event-views-") as folder:
        ledger = EventLedger(Path(folder) / "preview.sqlite", board_events())
        try:
            scope = EventScope("local", "fixture", "whiteboard", "lab", "board-A", "example", 1)
            ledger.authorize(scope, grants=frozenset({"emit", "subscribe", "read"}))
            args = (scope, "board.question.created", 1, {"resource": "board-A"})
            ledger.subscribe(*args, EventConsumer("panel"))
            (receipt,) = ledger.commit(
                *args,
                event_id="q1",
                revision=1,
                cause="explain",
                data={"region": "R2", "question": "Why?"},
            )
            message = ledger.read(scope, receipt.operation)
            assert receipt.action == "project"
        finally:
            ledger.close()
    values = (
        message["event"],
        str(message["revision"]),
        message["data"]["region"],
        message["data"]["question"],
    )
    expected = " · ".join(values)
    # Only the fixture harness executes these fixed modules. The event cannot supply code.
    ts = 'import {project} from "./question.ts"; import fs from "node:fs"; console.log(project(JSON.parse(fs.readFileSync(0,"utf8"))));'
    lua = 'local project = dofile("question.lua"); print(project({name=arg[1], version=tonumber(arg[2]), event=arg[3],revision=tonumber(arg[4]),data={region=arg[5],question=arg[6]}}))'

    def run(command, data):
        return subprocess.run(
            command, cwd=root, input=data, text=True, capture_output=True, timeout=5, check=True
        ).stdout.strip()

    typescript = run(["node", "--input-type=module", "-e", ts], json.dumps(message))
    lua_output = run(["lua", "-", message["name"], str(message["version"]), *values], lua)
    if expected != typescript or expected != lua_output:
        raise ValueError("projection mismatch")
    return {
        "python": expected,
        "typescript": typescript,
        "lua": lua_output,
        "action": receipt.action,
    }


if __name__ == "__main__":
    print(json.dumps(preview(), ensure_ascii=False))
