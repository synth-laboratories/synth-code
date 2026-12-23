"""Read-only data mount. Refreshes clocks without consuming document revisions."""

from __future__ import annotations

import argparse
import hashlib
import json
import select
import socket
import threading
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from ..terminal_output import print_text
from . import Refusal, hosts, web
from .trajectory import document

__all__ = ["TrajectoryMount", "main"]


class TrajectoryMount:
    def __init__(self, path: Path, *, cursor=None, live=False, replay=False, render=document):
        if live and (cursor is not None or replay):
            raise ValueError("Choose live time or a fixed cursor")
        self.path = path
        self.cursor = cursor
        self.live = live
        self.render = render
        self.lock = threading.Condition()
        self.page = "timeline"
        self.epoch = 0
        from synth_containers.tracing.trajectory import Journal

        with closing(Journal.reader(path)) as reader:
            self.name = reader.run
            self.limit = reader.head if replay else None
            if replay:
                if self.limit < 2 or (cursor is not None and not 1 <= cursor <= self.limit):
                    raise ValueError("Replay needs at least two events and a valid cursor")
                self.cursor = cursor if cursor is not None else 1

    def frame(self):
        from synth_containers.tracing.trajectory import Journal

        with self.lock:
            cursor, page, epoch = self.cursor, self.page, self.epoch
        with closing(Journal.reader(self.path)) as j:
            if j.run != self.name:
                raise ValueError("Source changed during replay")
            n = j.head if cursor is None else cursor
            now = datetime.now(UTC).isoformat() if self.live else None
            doc = self.render(j, n, now)
        pages = doc["pages"]
        index = next((i for i, p in enumerate(pages) if p["id"] == page), 0)
        if self.limit is not None:
            pages[0]["blocks"].insert(
                0,
                {
                    "kind": "slider",
                    "label": f"Replay · event {n} of {self.limit}",
                    "min": 1,
                    "max": self.limit,
                    "number": n,
                },
            )
        digest = hashlib.sha256(
            json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return {
            "title": doc["title"],
            "digest": digest,
            "revision": n,
            "index": index,
            "epoch": epoch,
            "ids": [p["id"] for p in pages],
            "names": [p["name"] for p in pages],
            "blocks": pages[index]["blocks"],
            # The archive watermark stays fixed when the viewer seeks backwards.
            "through": self.limit if self.limit is not None else n,
            **({"replay": True} if self.limit is not None else {}),
        }

    def select(self, frame, page):
        with self.lock:
            if frame["epoch"] != self.epoch or page not in frame["ids"]:
                raise Refusal("stale_cursor")
            self.page = page
            self.epoch += 1
            self.lock.notify_all()

    def report(self, frame, host, *args, **kwargs):
        return {"readonly": True, "digest": frame["digest"]}

    def interact(self, frame, index, input):
        if self.limit is None or frame["index"] != 0 or type(index) is not int or index != 0:
            raise Refusal("read_only_source")
        if not isinstance(input, dict) or input.get("kind") != "slide":
            raise Refusal("invalid_seek")
        target = input.get("number")
        if type(target) is not int or not 1 <= target <= self.limit:
            raise Refusal("invalid_seek")
        with self.lock:
            if frame["epoch"] != self.epoch or frame["revision"] != self.cursor:
                raise Refusal("stale_cursor")
            self.cursor = target
            self.epoch += 1
            self.lock.notify_all()

    def source_updates(self, fd):
        from ..companion.bridge_stream import encode_push_frame

        last = None
        while True:
            frame = self.frame()
            key = (frame["digest"], frame["epoch"])
            if key != last:
                yield encode_push_frame(
                    "resync",
                    attachment=self.name,
                    after=0,
                    through=frame["through"],
                    changes=[frame],
                )
                last = key
            # Web controls arrive on a separate connection. Wake every subscriber on
            # a seek and check for disconnected clients even when the replay is idle.
            if self.limit is not None and isinstance(fd, socket.socket):
                with self.lock:
                    changed = self.lock.wait_for(
                        lambda seen=frame["epoch"]: self.epoch != seen, timeout=1
                    )
                if not changed and select.select([fd], [], [], 0)[0]:
                    yield None
            elif select.select([fd], [], [], 1)[0]:
                yield None


def main(render=document):
    p = argparse.ArgumentParser()
    p.add_argument("cache", type=Path)
    p.add_argument("host", choices=["rex", "web", "swift", "sync", "import", "capture"])
    p.add_argument("--swift", type=Path)
    p.add_argument("--source", type=Path)
    p.add_argument("--run")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--through", type=int)
    group.add_argument("--live", action="store_true")
    p.add_argument("--replay", action="store_true", help="Browse a frozen event range")
    args = p.parse_args()
    if args.replay and (args.live or args.host not in ("rex", "swift", "web")):
        p.error("--replay needs an archived viewer")
    if args.host in ("sync", "capture", "import"):
        if not args.source or args.through is not None:
            p.error("An input source and no playback cursor are required")
        if args.host == "import":
            if args.cache.exists() or args.live:
                p.error("Import needs a fresh cache and a finite input")
            from .trajectory import open_source

            with closing(open_source(args.source, args.cache)) as reader:
                print_text(str(reader.head))
            return
        if not args.run:
            p.error("Missing --run")
        if args.host == "capture":
            from synth_containers.tracing.adapters.atif_v2 import follow
            from synth_containers.tracing.trajectory import Journal

            with closing(Journal(args.cache, args.run)) as sink:
                for through in follow(args.source, sink):
                    print(through, flush=True)
            return
        import time

        from synth_containers.tracing.trajectory import Journal

        from ..client import Client
        from .trajectory import sync

        with (
            Client(args.source, args.run) as client,
            closing(Journal(args.cache, args.run)) as sink,
        ):
            last = None
            while True:
                n = sync(client, sink)
                if n != last:
                    print(n, flush=True)
                    last = n
                if not args.live:
                    return
                time.sleep(1)
    source = TrajectoryMount(
        args.cache, cursor=args.through, live=args.live, replay=args.replay, render=render
    )
    if args.host == "rex":
        return hosts.terminal(source)
    if args.host == "swift":
        if not args.swift:
            p.error("--swift requires the native renderer path")
        return hosts.swift(source, args.swift.resolve(strict=True))
    http, url = web.server(source)
    with http:
        print(url, flush=True)
        http.serve_forever()


if __name__ == "__main__":
    main()
