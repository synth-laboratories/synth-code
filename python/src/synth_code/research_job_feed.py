"""Attach the bundled job source in a process independent of the invoking CLI."""

import subprocess
import sys
import threading
import time
from pathlib import Path

from .client import Client
from .glyph_registration import register_glyph_source
from .pack_source import attach_source
from .runtime_refusal import RuntimeNotRunning


def start(client, job, turn, tool_id):
    source = "job-" + job.identity[:32]
    glyph_root = job.directory / "glyph"
    glyph_root.mkdir(mode=0o700, exist_ok=True)
    register_glyph_source(client, source, glyph_root)
    command = [
        sys.executable,
        "-P",
        "-m",
        __name__,
        str(client.state),
        client.run,
        source,
        job.scope[2],
    ]
    if turn is not None:
        command.extend([turn, tool_id])
    with (job.directory / "feed.log").open("ab") as log:
        worker = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
    threading.Thread(target=worker.wait, daemon=True).start()


if __name__ == "__main__":
    state, run, source, operation, *anchor = sys.argv[1:]
    for delay in (0, 0.25, 1, 2, 4, 8, 16, 30):
        time.sleep(delay)
        try:
            with Client(Path(state), run) as client:
                attach_source(
                    client,
                    "jobs",
                    source,
                    operation,
                    turn=anchor[0] if anchor else None,
                    tool_id=anchor[1] if anchor else None,
                )
            break
        except (RuntimeNotRunning, ConnectionError):
            if delay == 30:
                raise
