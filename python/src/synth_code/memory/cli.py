"""`synth-code memory record|list|index`: local, no daemon needed."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ..terminal_output import print_text
from .entry import EntryId
from .errors import MemoryRefusal
from .index import render_index, store_names, write_index
from .paths import memory_home
from .research import Experiment, append_log, record_experiment
from .store import open_store

__all__ = ["parsers", "run"]

_LIST_OWNER = "memory"


def parsers(sub: argparse.ArgumentParser) -> None:
    verbs = sub.add_subparsers(dest="memory_verb", required=True)
    record = verbs.add_parser("record", help="Record to the research-logs store")
    target = record.add_mutually_exclusive_group(required=True)
    target.add_argument("--investigation", help="Append TEXT to research/<investigation>/log.md")
    target.add_argument("--experiment", help="Record research/experiments/<id>.md")
    record.add_argument("text", nargs="?", default="", help="Log text, or the experiment hypothesis")
    record.add_argument("--outcome", default="")
    record.add_argument("--conditions", default="")
    record.add_argument("--evaluator", default="")
    record.add_argument("--run-id", dest="run_ref", default="")
    record.add_argument("--artifact", action="append", default=[])
    record.add_argument("--in", dest="in_investigation", default="")
    listing = verbs.add_parser("list", help="List the winning entries")
    listing.add_argument("--store")
    verbs.add_parser("index", help="Regenerate and commit MEMORY.md, then print it")


def _record(home, args: dict) -> dict:
    if args["investigation"]:
        receipt = append_log(home, args["investigation"], args["text"])
    else:
        receipt = record_experiment(home, Experiment(
            id=EntryId(args["experiment"]), hypothesis=args["text"], outcome=args["outcome"],
            conditions=args["conditions"], evaluator=args["evaluator"], run=args["run_ref"],
            artifacts=tuple(args["artifact"]), investigation=args["in_investigation"],
        ))
    return {"path": str(receipt.path), "commit": str(receipt.commit),
            "redacted": [str(kind) for kind in receipt.redacted]}


def run(args: dict, *, workspace: Path) -> int:
    home = memory_home(workspace)
    verb = args["memory_verb"]
    try:
        if verb == "record":
            if not args["text"].strip():
                raise SystemExit("synth-code memory record: TEXT is required")
            print(json.dumps(_record(home, args)))
        elif verb == "list":
            names = [args["store"]] if args["store"] else [s.value for s in store_names(home)]
            for name in names:
                for resolved in open_store(home, name, owner=_LIST_OWNER).walk():
                    print_text(f"{resolved.key}\t{resolved.scope}\t{resolved.entry.title}")
        else:
            write_index(home)
            print_text(render_index(home), end="")
    except MemoryRefusal as refusal:
        print(json.dumps({"error": refusal.payload()}), file=sys.stderr)
        return 2
    return 0
