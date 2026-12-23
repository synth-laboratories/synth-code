"""Native host transports. The daemon resolves navigation conflicts."""

import json
import os
import shutil
import subprocess
import sys
import termios
import tty
from contextlib import closing, contextmanager

from ..terminal_output import print_text, visible_text
from . import Refusal
from .stream import updates


def glyph(frame, width=80):
    from synth_code_plugins.glyph.portals import lines

    return "\n".join(row.text for row in lines(frame, width))


def navigate(portal, frame, index):
    if 0 <= index < len(frame["ids"]):
        try:
            portal.select(frame, frame["ids"][index])
        except Refusal as error:
            if str(error) != "stale_cursor":
                raise


@contextmanager
def keyboard():
    fd = sys.stdin.fileno()
    settings = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        yield fd
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, settings)


def command(line):
    fields = line.split(maxsplit=2)
    kind, index, value = fields
    data = {"kind": kind}
    if kind == "slide":
        data["number"] = int(value)
    elif kind == "choose":
        data["selected"] = int(value)
    elif kind == "submit":
        data["answer"] = value
    elif kind == "cell":
        row, column, text = value.split(maxsplit=2)
        data.update(row=int(row), column=int(column), value=text)
    elif kind == "toggle":
        a, b = value.split()
        data.update({"from": int(a), "to": int(b)})
    else:
        raise ValueError("Unknown control")
    return int(index), data


def terminal(portal):
    offset = 0
    height = 1
    pending = None
    status = ""
    with keyboard() as fd, closing(updates(portal, fd)) as stream:
        for packet in stream:
            if packet:
                frame = packet["changes"][0]
                offset = 0
                if pending is not None:
                    pending = None
                    status = "Revision changed"
            else:
                button = os.read(fd, 1)
                if not button or (pending is None and button == b"q"):
                    return
                if pending is not None:
                    if button in (b"\n", b"\r"):
                        try:
                            portal.interact(frame, *command(pending.decode()))
                            status = ""
                        except ValueError as exc:
                            status = str(exc)
                        pending = None
                    elif button == b"\x1b":
                        pending = None
                    elif button in (b"\x7f", b"\x08"):
                        pending = pending[:-1]
                    elif button >= b" " and len(pending) < 2048:
                        pending += button
                elif button in (b"[", b"]") and frame.get("replay") and frame["index"] == 0:
                    slider = frame["blocks"][0]
                    number = slider["number"] + (1 if button == b"]" else -1)
                    if slider["min"] <= number <= slider["max"]:
                        portal.interact(frame, 0, {"kind": "slide", "number": number})
                elif button == b":":
                    pending = b""
                elif button in (b"j", b"k"):
                    navigate(
                        portal, frame, frame["index"] + (1 if button == b"j" else -1)
                    )
                elif button in (b" ", b"b"):
                    offset = max(0, offset + (height if button == b" " else -height))
            size = shutil.get_terminal_size()
            lines = glyph(frame, max(1, size.columns - 1)).splitlines()
            height = max(1, size.lines - 2)
            offset = min(offset, max(0, len(lines) - height))
            footer = (
                ":" + pending.decode(errors="replace")
                if pending is not None
                else f"{frame['digest'][:12]} · {offset + 1}–{min(offset + height, len(lines))}/{len(lines)} {status}"
            )
            print(
                "\033[2J\033[H"
                + visible_text("\n".join(lines[offset : offset + height]) + "\n" + footer),
                flush=True,
            )
            if packet:
                portal.report(frame, "rex", size.columns, height, len(lines) > height)


def swift(portal, binary):
    with subprocess.Popen(
        [binary], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0
    ) as app:
        try:
            with closing(updates(portal, app.stdout)) as stream:
                for packet in stream:
                    if packet:
                        frame = packet["changes"][0]
                        app.stdin.write(
                            (json.dumps(frame, ensure_ascii=False) + "\n").encode()
                        )
                        continue
                    line = app.stdout.readline(16384)
                    if not line:
                        break
                    op, rev, position, value = line.decode().split(maxsplit=3)
                    if op == "frame":
                        print(line.decode().strip(), flush=True)
                    elif (int(rev), int(position)) == (
                        frame["revision"],
                        frame["epoch"],
                    ):
                        if op == "select":
                            navigate(portal, frame, int(value))
                        elif op == "report":
                            portal.report(frame, "swift", **json.loads(value))
                        elif op == "input":
                            try:
                                portal.interact(frame, **json.loads(value))
                            except Refusal as exc:
                                print(str(exc), file=sys.stderr)
        finally:
            app.stdin.close()
            if app.poll() is None:
                app.terminate()


def gallery(client, query, mount):
    """Browse this run without granting a web client access to its library."""
    from . import Portal, request

    while True:
        records = request(client, op="list")["items"]
        results = [
            row
            for row in records
            if query.casefold() in (row["name"] + " " + row["title"]).casefold()
        ]
        print("\033[2J\033[HPortals · " + str(len(results)))
        for i, item in enumerate(results, 1):
            pins = (
                " · pinned " + ", ".join(map(str, item["pins"])) if item["pins"] else ""
            )
            print_text(
                f"{i:>3}  {item['title']}  ·  {item['name']}  ·  r{item['revision']}{pins}"
            )
        if not sys.stdin.isatty():
            return
        choice = input("› ").strip()
        if not choice or choice == "q":
            return
        if (
            choice.isascii()
            and choice.isdigit()
            and len(choice) <= 2
            and 1 <= int(choice) <= len(results)
        ):
            terminal(Portal(client, results[int(choice) - 1]["name"], mount))
        else:
            query = choice
