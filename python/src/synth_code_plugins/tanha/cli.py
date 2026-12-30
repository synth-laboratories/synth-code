"""`synth-code tanha retrieve|propose|adopt|supersede`: Tanha's agent tools on the real daemon.

Runs host-side inside the session client. `propose` files an effect through the daemon's
approval path (`propose` op); the owner approves it (`synth-code approve`, the TUI card) and it
is executed; only then `adopt` / `supersede` with the effect id write `memory/tanha/`.
`retrieve` journals every read as `memory.read.recorded` before printing.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from synth_code.memory import MemoryReadRefused, MemoryRefusal, ReadLog, Scope, journal_reads, memory_home, session_home
from synth_code.memory.errors import MemoryStage

from .errors import TanhaRefusal
from .model import Family
from .tools import call_adopt, call_propose, call_propose_withdrawal, call_retrieve, call_supersede, call_withdraw

__all__ = ["PLUGIN", "parsers", "run"]

PLUGIN = "tanha"
_ACTIVE = "active"


def parsers(sub: argparse.ArgumentParser) -> None:
    verbs = sub.add_subparsers(dest="tanha_verb", required=True)
    retrieve = verbs.add_parser("retrieve", help="Adopted standards and taste with their revision (journaled)")
    retrieve.add_argument("--family", choices=[family.value for family in Family])
    propose = verbs.add_parser("propose", help="File an adoption for owner approval (writes nothing)")
    propose.add_argument("family", choices=[family.value for family in Family])
    propose.add_argument("id")
    propose.add_argument("title")
    propose.add_argument("body")
    propose.add_argument("--scope", choices=[Scope.USER.value, Scope.PROJECT.value], default=Scope.USER.value)
    propose.add_argument("--supersedes", help="Id of the adopted entry this one replaces")
    retire = verbs.add_parser("propose-withdrawal", help="Request withdrawal of an adopted standard")
    retire.add_argument("family", choices=[family.value for family in Family])
    retire.add_argument("id")
    retire.add_argument("--scope", required=True, choices=[Scope.USER.value, Scope.PROJECT.value])
    for verb in ("adopt", "supersede", "withdraw"):
        applied = verbs.add_parser(verb, help=f"Apply an approved, executed {verb} effect")
        applied.add_argument("effect")


class TanhaDisabled(MemoryRefusal):
    """The pack is off: `synth-code plugins enable tanha` is the approved effect that turns it on."""

    code = "plugin_disabled"


def _result(args: dict, client, workspace: Path) -> object:
    home = memory_home(workspace)
    verb = args["tanha_verb"]
    if verb == "retrieve":
        log = ReadLog()
        rows = call_retrieve(session_home(client, workspace), log, {"family": args["family"]} if args["family"] else {})
        reads = log.drain()
        seqs = journal_reads(client, reads, plugin=PLUGIN)
        return {"entries": rows, "reads": [read.payload() for read in reads], "journaled": list(seqs),
                "withheld": log.withheld, "local_only_because_origin_unreadable": list(log.origin_unreadable)}
    if verb == "propose":
        raw: dict[str, object] = {key: args[key] for key in ("family", "id", "title", "body", "scope")}
        if args["supersedes"]:
            raw["supersedes"] = args["supersedes"]
        return call_propose(client, home, raw)
    if verb == "propose-withdrawal":
        return call_propose_withdrawal(client, home, {key: args[key] for key in ("family", "id", "scope")})
    if verb == "withdraw":
        return call_withdraw(client, home, {"effect": args["effect"]})
    if verb == "adopt":
        return call_adopt(client, home, {"effect": args["effect"]})
    return call_supersede(client, home, {"effect": args["effect"]})


def run(args: dict, *, client, workspace: Path, pack_status: str | None) -> int:
    """`client` is the session's connected daemon client (approval ops and read journaling)."""
    try:
        if pack_status != _ACTIVE:
            raise TanhaDisabled(MemoryStage.GUARD, f"tanha pack is {pack_status or 'disabled'}")
        print(json.dumps(_result(args, client, workspace)))
        return 0
    except (MemoryRefusal, TanhaRefusal) as refusal:
        print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
        return 2
    except MemoryReadRefused as refused:
        error = {"code": refused.code, "stage": "journal", "store": refused.read.store, "id": refused.read.id}
        print(json.dumps({"error": error}), file=sys.stderr)
        return 2
