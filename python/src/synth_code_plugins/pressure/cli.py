"""`synth-code pressure record|retrieve`: the agent's Pressure tools, as shell commands.

The agent reaches packs through the shell (see SKILL.md), like the other bundled packs.
Writes and reads run host-side through the memory API; the isolated backend only validates.
Every retrieval journals each read as `memory.read.recorded` (path, commit, sha256) through the
daemon op `memory.read.record` before printing, and prints the journal seqs with the records.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from synth_code.memory import MemoryReadRefused, MemoryRefusal, ReadLog, journal_reads, memory_home, session_home
from synth_code.memory.errors import MemoryStage

from .records import FeedbackKind, FeedbackScope, RecordState
from .tools import call_record, call_retrieve

__all__ = ["parsers", "run"]


def parsers(sub: argparse.ArgumentParser) -> None:
    verbs = sub.add_subparsers(dest="pressure_verb", required=True)
    record = verbs.add_parser("record", help="Record a mistake, learning, desire, papercut or decision")
    record.add_argument("kind", choices=[kind.value for kind in FeedbackKind])
    record.add_argument("title")
    record.add_argument("body")
    record.add_argument("--scope", choices=[scope.value for scope in FeedbackScope], default="project")
    record.add_argument("--tag", action="append", default=[])
    record.add_argument("--supersedes", help="Id of the decision this one replaces")
    retrieve = verbs.add_parser("retrieve", help="Read matching records (journaled)")
    retrieve.add_argument("--kind", choices=[kind.value for kind in FeedbackKind])
    # Not `--state`: the global `--state` (daemon state dir) shares the namespace.
    retrieve.add_argument("--record-state", dest="record_state", choices=[state.value for state in RecordState])


class PressureDisabled(MemoryRefusal):
    """The pack is off: `synth-code plugins enable pressure` is the approved effect that turns it on."""

    code = "plugin_disabled"


_ACTIVE = "active"


PLUGIN = "pressure"


def run(args: dict, *, client, workspace: Path, pack_status: str | None) -> int:
    """`client` is the session's connected daemon client; retrieval journals through it."""
    home = memory_home(workspace)
    try:
        if pack_status != _ACTIVE:
            raise PressureDisabled(MemoryStage.GUARD, f"pressure pack is {pack_status or 'disabled'}")
        if args["pressure_verb"] == "record":
            raw: dict[str, object] = {
                "kind": args["kind"], "title": args["title"], "body": args["body"],
                "scope": args["scope"], "tags": list(args["tag"]),
            }
            if args["supersedes"]:
                raw["supersedes"] = args["supersedes"]
            print(json.dumps(call_record(home, raw)))
            return 0
        log = ReadLog()
        filters = {key: args[arg] for key, arg in (("kind", "kind"), ("state", "record_state")) if args[arg]}
        rows = call_retrieve(session_home(client, workspace), log, filters)
        reads = log.drain()
        seqs = journal_reads(client, reads, plugin=PLUGIN)
        print(json.dumps({"records": rows, "reads": [read.payload() for read in reads], "journaled": list(seqs),
                          "withheld": log.withheld, "local_only_because_origin_unreadable": list(log.origin_unreadable)}))
        return 0
    except MemoryRefusal as refusal:
        print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
        return 2
    except MemoryReadRefused as refused:
        error = {"code": refused.code, "stage": "journal", "store": refused.read.store, "id": refused.read.id}
        print(json.dumps({"error": error}), file=sys.stderr)
        return 2
