"""Render in a dedicated Rex terminal with fresh optical guards for each frame."""

from __future__ import annotations

import json
import os
import secrets
import socket
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from ..terminal_output import visible_text
from .hosts import glyph


def paint(frame, color):
    columns, rows = os.get_terminal_size()
    width = min(100, columns - 2)
    if width < 36 or rows < 9:
        raise ValueError("rex_viewport_too_small")
    lines = glyph(frame, width).splitlines()[: rows - 5]
    lines.append(frame["digest"][:12])
    band = "\033[48;2;" + color.replace(",", ";") + "m" + " " * width + "\033[0m"
    print(
        "\033[?25l\033[2J\033[H" + "\n".join([band, visible_text("\n".join(lines)), band]), end="", flush=True
    )


def display(path):
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen(1)
        listener.settimeout(360)
        print("Portal · Rex", flush=True)
        while True:
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(3)
                with conn.makefile("rb") as stream:
                    frame, color = json.loads(stream.readline(65536))
                paint(frame, color)
                conn.sendall(b"1")


@contextmanager
def pane(state, rex, helper):
    from .capture import run

    if not helper:
        yield None
        return
    label = "Portal-" + secrets.token_hex(6)
    with tempfile.TemporaryDirectory(dir=state) as root:
        path = Path(root) / "display"
        session = json.loads(
            run(
                rex,
                "session",
                "new",
                label,
                "--cwd",
                root,
                "--json",
                "--shell=none",
                "--",
                sys.executable,
                "-I",
                "-m",
                "synth_code.portals.native_rex",
                path,
            )
        )
        try:
            print(label, flush=True)
            deadline = time.monotonic() + 6
            while not path.is_socket():
                if time.monotonic() > deadline:
                    raise TimeoutError("rex_start")
                time.sleep(0.05)

            def snapshot(frame, target):
                color = ",".join(str(secrets.randbelow(180) + 40) for _ in range(3))
                with socket.socket(socket.AF_UNIX) as conn:
                    conn.settimeout(3)
                    conn.connect(str(path))
                    conn.sendall(
                        json.dumps([frame, color], ensure_ascii=False).encode() + b"\n"
                    )
                    if conn.recv(1) != b"1":
                        raise ValueError("rex_missing_ack")
                run(helper, label, color, target, timeout=7)

            yield snapshot
        finally:
            run(rex, "session", "kill", session["session_id"])


if __name__ == "__main__":
    display(Path(sys.argv[1]))
