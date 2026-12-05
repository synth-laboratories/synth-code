"""Open a specific saved event in an explicitly selected Rex pane, without shell injection."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from .history import events


def show(client, seq, session, block):
    if not session.startswith("session:") or not block.startswith("block:"):
        raise ValueError("Explicit Rex session and pane IDs are required")
    event = next(events(client, after=seq - 1, until=seq), None)
    if event is None:
        raise ValueError("Unknown source cursor")
    cli = Path(sys.executable).parent / "synth-code"
    result = subprocess.check_output(
        [
            "rex",
            "split",
            "-s",
            session,
            "-b",
            block,
            "--json",
            "--focus=false",
            "--shell",
            "none",
            "--",
            str(cli),
            "--state",
            str(client.state.resolve()),
            "--run",
            client.run,
            "attach",
            "--event",
            str(seq),
        ],
        text=True,
        timeout=10,
    )
    return {
        "run": client.run,
        "seq": seq,
        "session": session,
        "anchor": block,
        "viewer": json.loads(result),
    }


def custody(client, action, effect_id, **binding):
    """Route every managed source-view split through native effect custody."""
    if action not in {"open", "lookup", "close"}:
        raise ValueError("Unknown Rex view action")
    return client.send(f"rex_{action}_view", effect_id=effect_id, **binding)
