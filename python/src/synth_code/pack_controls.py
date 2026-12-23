"""Send one owner-confirmed control to a run that a pack launched."""

from __future__ import annotations

import json
from pathlib import Path

from . import plugin_commands

__all__ = ["control_run"]


def control_run(client, pack: str, verb: str, run_id: str, *, run=plugin_commands.run) -> str:
    """Propose, approve and make the pack's own call; return the status the run answered with.

    The owner's confirmation is the approval, so the journal holds the same proposal,
    approval and receipt as `synth-code plugins call`.
    """
    workspace = Path(client.send("describe")["target"])
    call = {"plugin_action": "call", "pack": pack, "verb": verb,
            "arguments": json.dumps({"run_id": run_id})}
    proposed = run(client, workspace, **call)
    client.send("approve", effect=proposed["effect"], digest=proposed["digest"])
    client.send("execute", effect=proposed["effect"])
    return run(client, workspace, effect=proposed["effect"], **call)["status"]
