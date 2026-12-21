"""Read-only local campaign view backed by the local econ monitor receipt."""

from __future__ import annotations

import argparse
import hashlib
import json
import threading
import time
from pathlib import Path

from synth_code.portals import hosts, web
from synth_code.portals.trajectory import duration, safe
from synth_code.portals.trajectory_host import TrajectoryMount

from .network_creation import _SECOND, _theta

__all__ = ["Campaign", "main"]


def text(label, value):
    return {"kind": "text", "label": label, "value": safe(value)}


def clock(stamp):
    return time.strftime("%H:%M:%S %Z", time.localtime(stamp))


def overview(rows):
    runs = [["Problem", "Stage", "NL elapsed", "NL left", "Drafts"]]
    refs = [["Prior result", "Record"]]
    for key, r in rows.items():
        name = f"FE{key} · {r['name']}"
        if r["phase"] == "Lean reference":
            refs.append(
                [name, "Published" if key in {"188", "189"} else "Compiled · review pending"]
            )
        elif "cap" in r:
            runs.append(
                [
                    name,
                    r["phase"],
                    duration(r["seconds"]),
                    duration(max(0, r["cap"] - r["seconds"])),
                    str(r["checkpoints"]),
                ]
            )
        else:
            runs.append([name, r["phase"], "—", "—", "—"])
    return [
        {"kind": "table", "label": "Astra 6.3 · xhigh", "rows": runs},
        {"kind": "table", "label": "References", "rows": refs},
    ]


def detail(key, r):
    blocks = [text(f"FE{key} · {r['name']}", r["phase"])]
    if "error" in r:
        return blocks + [text("Monitor", r["error"])]
    if "cap" in r:
        blocks.append(
            text(
                "NL budget",
                f"{duration(r['seconds'])} of {duration(r['cap'])} · pass {r['pass_number']} · {r['checkpoints']} new drafts · last event {clock(r['last'])}",
            )
        )
        if r.get("finding"):
            blocks.append(text("Review", r["finding"]))
        if "note" in r:
            note = r["note"]
            blocks.append(text(r["observer"] + " · unverified", note["sketch"]))
            blocks.append(text("Change" if r["checkpoints"] else "Starting point", note["change"]))
            blocks.extend(
                [
                    text("Open gap", note["gap"]),
                    text("Possible next step", note["outlook"]),
                    text("Draft excerpt", note["evidence"]),
                ]
            )
            if key == "192" and r["digest"] == _SECOND:
                blocks.append(_theta())
        else:
            blocks.append(text("Observer", r["observer"]))
    elif key == "198":
        blocks.append(text("Scope", "Effective exact series. The numerical estimate is excluded."))
    blocks.append(text("Source · SHA-256", r["digest"]))
    return blocks


class Campaign(TrajectoryMount):
    def __init__(self, path: Path):
        self.path = path
        self.name = path.parent.name
        self.lock = threading.Condition()
        self.page = "overview"
        self.epoch = 0
        self.limit = self.cursor = None
        self.live = True

    def frame(self):
        with self.lock:
            page, epoch = self.page, self.epoch
        status = json.loads(self.path.read_bytes())
        if status["schema"] != "featured-monitor/1":
            raise ValueError("Unsupported monitor schema")
        rows = status["rows"]
        ids = ["overview", *("fe" + key for key in rows)]
        index = ids.index(page)
        rev = status["revision"]
        stamp = rev / 1000
        state = (
            "Finished"
            if status["finished"]
            else ("Stale snapshot" if time.time() - stamp > 20 else "Updated")
        )
        blocks = [text(state, clock(stamp))]
        blocks.extend(detail(page[2:], rows[page[2:]]) if index else overview(rows))
        digest = hashlib.sha256(json.dumps(blocks, sort_keys=True).encode()).hexdigest()
        return {
            "title": "Econ · Featured research",
            "digest": digest,
            "revision": rev,
            "through": rev,
            "index": index,
            "epoch": epoch,
            "ids": ids,
            "names": ["Overview", *(name.upper() for name in ids[1:])],
            "blocks": blocks,
        }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("status", type=Path)
    parser.add_argument("host", choices=["web", "swift", "rex"])
    parser.add_argument("--swift", type=Path)
    args = parser.parse_args()
    source = Campaign(args.status)
    source.frame()
    if args.host == "rex":
        return hosts.terminal(source)
    if args.host == "swift":
        if not args.swift:
            parser.error("--swift requires a renderer")
        return hosts.swift(source, args.swift.resolve(strict=True))
    http, url = web.server(source)
    with http:
        print(url, flush=True)
        http.serve_forever()


if __name__ == "__main__":
    main()
