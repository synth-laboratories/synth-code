"""Owner CLI for live mounts and immutable revisions."""

import argparse
import difflib
import json
from pathlib import Path

from synth_code.client import Client
from synth_code.terminal_output import print_text

from . import Portal, migrate, request
from .hosts import command, gallery, glyph, swift, terminal
from .web import server


def pretty(value):
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)


def main():
    parser = argparse.ArgumentParser(prog="synth-portal")
    parser.add_argument("state", type=Path)
    parser.add_argument("run")
    parser.add_argument(
        "action",
        choices=[
            "list",
            "gallery",
            "timeline",
            "bundle",
            "follow",
            "pin",
            "unpin",
            "inspect",
            "frame",
            "feedback",
            "vision",
            "simulate",
            "import",
            "patch",
            "select",
            "fork",
            "restore",
            "compare",
            "replay",
            "rex",
            "swift",
            "web",
            "preview",
            "mcp",
        ],
    )
    parser.add_argument("name", nargs="?")
    parser.add_argument("--mount")
    parser.add_argument("--rev", type=int)
    parser.add_argument("--base", type=int)
    parser.add_argument("--file", type=Path)
    parser.add_argument("--target")
    parser.add_argument("--mutation")
    parser.add_argument("--directed", action="store_true")
    for binary in ("rex", "chrome", "node"):
        parser.add_argument("--" + binary, type=Path)
    parser.add_argument("--native-rex", type=Path)
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--limit", type=int, default=4)
    args = parser.parse_args()
    action = args.action
    if action not in ("list", "gallery") and not args.name:
        parser.error("missing name")
    if action in ("patch", "restore", "compare") and args.base is None:
        parser.error("missing --base")
    if action in ("import", "patch", "swift") and not args.file:
        parser.error("missing --file")
    if action in ("fork", "select", "preview", "mcp", "simulate") and not args.target:
        parser.error("missing --target")
    if (
        action in ("compare", "restore", "fork", "preview", "pin", "unpin", "mcp")
        and not args.rev
    ):
        parser.error("missing --rev")
    with Client(args.state, args.run) as client:
        portal = Portal(
            client,
            args.name,
            args.mount or (action if action in ("web", "rex", "swift") else "reader"),
        )
        if action == "bundle":
            from .trajectory_bundle import bundle

            if not args.file:
                parser.error("bundle requires --file")
            data = bundle(client, args.name)
            args.file.touch(mode=0o600, exist_ok=False)
            args.file.write_bytes(data)
            return
        if action in ("timeline", "follow"):
            from .trajectory import timeline

            if not args.file:
                parser.error("timeline requires --file")
            return timeline(portal, args.file, args.rev, args.base or 0, follow=action == "follow")
        if action == "vision":
            from .capture import serve

            tools = (args.file, args.rex, args.chrome, args.node)
            if not all(tools):
                parser.error("vision requires --file, --rex, --chrome and --node")
            if args.evidence:
                args.evidence.mkdir(mode=0o700)
            return serve(
                portal,
                *(path.resolve(strict=True) for path in tools),
                args.limit,
                args.native_rex.resolve(strict=True) if args.native_rex else None,
                args.evidence,
            )
        if action == "gallery":
            return gallery(client, args.name or "", args.mount or "gallery")
        if action == "list":
            reply = request(client, op="list")
        elif action == "mcp":
            from .bridge import reader

            return reader(portal, args.rev, args.target.split(",")).run(
                transport="stdio"
            )
        elif action in ("pin", "unpin"):
            reply = portal.call("pin", rev=args.rev, remove=action == "unpin")
        elif action == "inspect":
            reply = portal.inspect(args.rev)
        elif action == "simulate":
            reply = portal.interact(
                portal.frame(args.rev), *command(args.target), simulate=True
            )
        elif action == "feedback":
            reply = portal.call("feedback")
        elif action == "frame":
            reply = portal.frame(args.rev)
        elif action == "select":
            reply = portal.select(portal.frame(), args.target)
        elif action == "fork":
            reply = portal.fork(args.target, args.rev)
        elif action == "restore":
            reply = portal.restore(args.rev, args.base)
        elif action in ("patch", "import"):
            raw = json.loads(args.file.read_bytes())
            reply = (
                portal.patch(raw, args.base, args.mutation)
                if action == "patch"
                else portal.put(
                    migrate(raw, directed=args.directed), args.base or 0, args.mutation
                )
            )
        elif action == "compare":

            def lines(r):
                return pretty(portal.inspect(r)["document"]).splitlines()

            return print_text(
                "\n".join(
                    difflib.unified_diff(lines(args.base), lines(args.rev), lineterm="")
                )
            )
        elif action == "replay":
            return print_text(glyph(portal.frame(args.rev)))
        elif action == "rex":
            return terminal(portal)
        elif action == "swift":
            return swift(portal, args.file.resolve(strict=True))
        elif action == "preview":
            from .release import freeze

            bundle = freeze(portal, args.rev, args.target.split(","))
            reply = {"html": bundle.html, "manifest": bundle.manifest}
        elif action == "web":
            http, url = server(portal)
            with http:
                print(url, flush=True)
                return http.serve_forever()
        print_text(pretty(reply))


if __name__ == "__main__":
    main()
