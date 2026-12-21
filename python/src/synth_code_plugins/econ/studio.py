"""Bind a private reader to vacant panels of an explicitly enabled Synth Code run."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from uuid import uuid4

from synth_code.client import Client, Rejected

from .backend.synth_econ_project import EconError, encode, private_write
from .projection import snapshot
from .reader_server import serve

VIEWS = ("econ-arrivals", "econ-proof-review", "econ-research", "econ-learn-publish")
SLOTS = ("right.top", "right.bottom", "rex.split[right]", "rex.split[below]")


def stale_studio_mounts(client, layout):
    """Mount ids in the studio's slots that are its own dead panels: an Econ studio view whose
    Econ source has no connected reader (its desk closed; the native reader marks it stale).

    qvd55: after a desk closed, the visualizer mounted `econ-research` from that desk's source at
    right.top; it could only show "No data" and the next desk open was refused. A view from a
    connected source, or any other plugin's or view's panel, is never stale here.
    """
    stale = set()
    for mount in layout["layout"]["mounts"]:
        if mount.get("slot") not in SLOTS or mount.get("view_id") not in VIEWS:
            continue
        try:
            snapshot = client.send("source.snapshot", source=mount["source_id"])
        except Rejected:
            continue  # unreadable: not provably the studio's, keep it
        registration = snapshot.get("registration") or {}
        live = snapshot.get("live") or {}
        if registration.get("plugin") == "econ" and live.get("health") != "connected":
            stale.add(mount["id"])
    return frozenset(stale)


def changes_for(layout, source, stale=frozenset()):
    """Mount the four studio views; first unmount STALE (the studio's own dead panels)."""
    mounts = layout["layout"]["mounts"]
    occupied = {row["slot"] for row in mounts if row["id"] not in stale}
    if occupied.intersection(SLOTS):
        raise EconError("Econ studio needs four free panel slots. Existing layout preserved.")
    return [{"change": "unmount", "id": row["id"]} for row in mounts if row["id"] in stale] + [
        {
            "change": "mount",
            "mount": {
                "id": f"{source}-{i}",
                "source_id": source,
                "view_id": view,
                "slot": slot,
                "density": "full",
                "emits": None,
                "consumes": None,
            },
        }
        for i, (view, slot) in enumerate(zip(VIEWS, SLOTS, strict=True))
    ]


@contextmanager
def mounted(client, source, child):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if child is not None and child.poll() is not None:
            raise EconError("Econ feed exited. Check pack activation and workspace.")
        try:
            current = client.send("source.snapshot", source=source)
            if current["live"]["streams"]["status"].get("revision", 0):
                break
        except (Rejected, KeyError):
            pass
        time.sleep(0.2)
    else:
        raise EconError("Econ source registration timed out")
    layout = client.send("ui_manage", action="observe", args={})
    changes = changes_for(layout, source, stale_studio_mounts(client, layout))
    client.send(
        "ui_manage",
        action="apply",
        args={"expected_revision": layout["revision"], "changes": changes},
    )
    try:
        yield
    finally:
        layout = client.send("ui_manage", action="observe", args={})
        owned = {c["mount"]["id"] for c in changes if c["change"] == "mount"}
        remove = [
            {"change": "unmount", "id": m["id"]}
            for m in layout["layout"]["mounts"]
            if m["id"] in owned and m["source_id"] == source
        ]
        if remove:
            client.send(
                "ui_manage",
                action="apply",
                args={"expected_revision": layout["revision"], "changes": remove},
            )


def launch(
    project,
    *,
    state,
    workspace,
    run,
    open_browser,
    native=False,
    actor="reader",
    agent=None,
    grader=None,
):
    workspace = workspace.resolve(strict=True)
    if workspace.is_relative_to(project.root):
        raise EconError("Workspace must be outside the private project")
    source = "econ-" + uuid4().hex[:12]
    with (
        Client(state, run) as client,
        tempfile.TemporaryDirectory(prefix="econ-", dir=workspace) as tmp,
    ):
        from synth_code.plugin_commands import run as plugin_command

        status = plugin_command(client, workspace, plugin_action="status", pack="econ")
        if not status["enabled"]:
            raise EconError("Econ is disabled. Enable the pack in this run before opening studio.")
        layout = client.send("ui_manage", action="observe", args={})
        changes_for(layout, source, stale_studio_mounts(client, layout))
        if native:
            from .native import interactive

            return interactive(
                client, workspace, source, project, mounted, actor=actor, agent=agent, grader=grader
            )
        path = Path(tmp) / "econ-dashboard.json"
        lock = Lock()

        def publish(**kwargs):
            with lock:
                data = encode(snapshot(project, **kwargs))
                if len(data) > 16384:
                    raise EconError("Dashboard exceeds 16 KiB")
                private_write(path, data)

        publish()
        cmd = [
            str(Path(sys.executable).with_name("synth-code")),
            "--offline",
            "--state",
            str(state),
            "--workspace",
            str(workspace),
            "--run",
            run,
            "source-feed",
            "econ",
            source,
            "--endpoint",
            str(path),
        ]
        child = subprocess.Popen(cmd, stdout=subprocess.DEVNULL)
        try:
            with mounted(client, source, child):
                serve(
                    project,
                    [],
                    port=0,
                    publish=publish,
                    open_browser=open_browser,
                    feed=child,
                )
        finally:
            child.terminate()
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
