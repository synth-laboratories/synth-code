"""Rex and standalone text adapters. A durable claim precedes the physical split."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time

from .. import rex_view
from ..rex_protocol import ProgramStatus, capture_osc7577_token, scrub_osc7577_env
from . import panels, registration
from .state import Session
from .storage import key


def _anchor(client):
    from ..rex_lua import _scope
    block = os.environ.get("REX_BLOCK")
    if not block:
        raise ValueError("rex_unavailable")
    anchor = rex_view._native_job_runner(block)("anchor", client.state)
    session, block = _scope(anchor["session_id"], block)
    if anchor["block_id"] != block:
        raise ValueError("rex_anchor_mismatch")
    return {"session": session, "block": block, "host": anchor["host_id"]}


def _environment():
    env = scrub_osc7577_env()
    for name in ("REX_SERVER", "REX_BLOCK", "REX_SESSION", "REX_CLIENT"):
        env.pop(name, None)
    return env


def _split(session, name, anchor, launcher, position=None):
    from ..rex_lua import _scope
    client = session.client
    env = _environment()
    side = panels.Direction.model_validate(position or {"direction": "right"})
    args = [
        "split", "-s", anchor["session"], "-b", anchor["block"], "--json",
        "--split=" + side.direction, "--focus=false", "--label", "Side Angel · " + name, "--shell", "none", "--",
        str(launcher), "--offline", "--state", str(client.state.resolve()), "--workspace",
        str(session.local.workspace), "--run", client.run, "side-angel", "display", "--block", name,
    ]
    reply = rex_view._rex_output(args, env, stage="side_angel_split")
    ids = reply.get("block_ids")
    if not isinstance(ids, list) or len(ids) != 1:
        raise ValueError("rex_split_in_doubt")
    return _scope(anchor["session"], ids[0])[1]


def place(session, report):
    name = report["block"]
    if report["target"] != "rex" or report["visible"]:
        return report
    try:
        anchor = _anchor(session.client)
        launcher = registration.executable()
    except (OSError, ValueError, KeyError):
        return report | {"physical": "unavailable", "fallback": report["requested"]["labels"]}

    def claim(data, head, now):
        p = panels._block(data, name)
        if p.get("rex"):
            return False, p["rex"]
        if p["epoch"] != head.epoch or p["logical"] != report["logical"] or p["target"] != "rex":
            raise ValueError("block_changed")
        receipt = {"operation": key([head.scope, head.revision, name, anchor]), "anchor": anchor,
                   "status": "in_doubt", "at": now}
        p["rex"] = receipt
        return True, receipt

    admitted, receipt = session.apply(claim, expected=report["epoch"])
    if admitted:
        try:
            if _anchor(session.client) != anchor:
                raise ValueError("rex_anchor_changed")
            child = _split(session, name, anchor, launcher, report.get("position"))
        except (ValueError, OSError):
            return report | {"physical": "in_doubt", "fallback": report["requested"]["labels"]}

        def record(data, head, now):
            p = panels._block(data, name)
            if p.get("rex") != receipt:
                raise ValueError("split_receipt_changed")
            p["rex"] = receipt | {"child": child, "status": "created"}
            return p["rex"]

        receipt = session.apply(record, expected=report["epoch"])
    return panels.inspect(session, name) | {"physical": receipt["status"], "child": receipt.get("child")}


def control(session, op, *, role="owner"):
    if op.action == "position" and op.block and op.position:
        _, data = session.snapshot()
        if panels._block(data, op.block)["target"] == "rex":
            return _position(session, op, role)
    report = panels.command(session, op, role)
    if op.action == "discover":
        try:
            anchor = _anchor(session.client)
            report["anchor"] = {k: anchor[k] for k in ("session", "block")}
        except (OSError, ValueError, KeyError):
            report["anchor"] = None
    if op.action in ("open", "mirror", "split") and report["target"] == "rex":
        placed = place(session, report)
        if role != "owner":
            # A local placement receipt never widens host read permissions.
            report = panels.inspect(session, op.block, role=role)
            return report | {k: placed[k] for k in ("physical", "child") if k in placed}
        return placed
    return report


def _verify_child(session, name):
    """The child can start before its parent finishes recording the split."""
    _, data = session.snapshot()
    receipt = panels._block(data, name).get("rex", {})
    if receipt.get("status") == "in_doubt":
        return None
    if receipt.get("status") != "created":
        raise ValueError("rex_block_unconfirmed")
    anchor = _anchor(session.client)
    origin = receipt["anchor"]
    if anchor != {"session": origin["session"], "host": origin["host"], "block": receipt["child"]}:
        raise ValueError("rex_anchor_changed")
    return anchor["block"]


def follow(session: Session, name: str, stream=None, *, once=False, sleep=time.sleep):
    stream = stream or sys.stdout
    previous = None
    terminal = stream.isatty()
    program = child = None
    handoff = time.monotonic() + 5
    if terminal:
        capture_osc7577_token()
        stream.write("\x1b[?1049h\x1b[?25l")
    try:
        while True:
            size = shutil.get_terminal_size((80, 20))
            width, height = min(size.columns, 200), min(size.lines, 80)
            if width < 20 or height < 5:
                if previous:
                    panels.detach(session, name, previous)
                    previous = None
                if not terminal or once:
                    raise ValueError("display_too_small")
                sleep(.5)
                continue
            try:
                frame = panels.inspect(session, name, width=width, height=height)
            except ValueError as error:
                if str(error) == "block_missing":
                    return
                raise
            if frame["target"] not in {"rex", "text", "tui"}:
                raise ValueError("wrong_display")
            if terminal and frame["target"] == "rex":
                if child is None:
                    child = _verify_child(session, name)
                    if child is None:
                        if once or time.monotonic() >= handoff:
                            raise ValueError("rex_block_unconfirmed")
                        sleep(.1)
                        continue
                    program = ProgramStatus.connect(
                        session.client, cwd=session.local.workspace, stream=stream, display_block=name,
                    )
                if child != os.environ.get("REX_BLOCK"):
                    raise ValueError("rex_anchor_changed")
            if previous != frame["frame"]:
                labels = frame["requested"]["labels"]
                stream.write(("\x1b[H\x1b[2J" if terminal else "") + "\n".join(labels))
                stream.flush()
                previous = frame["frame"]
            if not terminal:
                stream.write("\n")
                return
            try:
                panels.present(session, name, frame["target"], previous, width, height,
                               display=child if frame["target"] == "rex" else None)
            except ValueError as error:
                if str(error) != "redraw_required":
                    raise
            if once:
                return
            sleep(.5)
    except KeyboardInterrupt:
        return
    finally:
        if program is not None:
            program.close_cleanly()
        if terminal:
            stream.write("\x1b[?25h\x1b[?1049l")
            stream.flush()
            if previous:
                try:
                    panels.detach(session, name, previous)
                except (ValueError, OSError):
                    pass

def _layout(client, name, ticket):
    """Only the existing foreground anchor and its own visible child are eligible."""
    from ..rex_lua import _scope

    anchor = ticket["anchor"]
    if _anchor(client) != anchor:
        raise ValueError("rex_anchor_changed")
    session, parent = _scope(anchor["session"], anchor["block"])
    _, child = _scope(session, ticket["child"])
    if parent == child:
        raise ValueError("rex_anchor_changed")
    env = _environment()
    tab = None
    for block in (parent, child):
        details = rex_view._rex_output(["block", "inspect", block, "-s", session, "--json"],
                                       env, stage="side_angel_placement")
        row = details["block"]
        if (row["block_id"] != block or row["host_id"] != anchor["host"] or row["placement"] != "placed"
                or not row["window_id"] or tab is not None and row["window_id"] != tab
                or block == child and row["label"] != "Side Angel · " + name):
            raise ValueError("rex_block_unconfirmed")
        tab = row["window_id"]
    info = rex_view._rex_output(["session", "inspect", session, "--json"], env, stage="side_angel_focus")
    windows = [w for w in info["windows"] if w["window_id"] == tab]
    if (info["session_id"] != session or info["active_window_id"] != tab or len(windows) != 1
            or windows[0]["focused_block_id"] != parent):
        raise ValueError("rex_focus_changed")
    return tab


def _move(ticket, destination):
    from ..limits import LIMITS
    anchor = ticket["anchor"]
    result = subprocess.run(
        ["rex", "--autostart=false", "move", ticket["child"], destination.direction, anchor["block"],
         "-s", anchor["session"]],
        env=_environment(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=LIMITS.rex_view_cli_timeout_seconds, check=False,
    )
    if result.returncode:
        raise ValueError("rex_move_unconfirmed")


def _position(session, op, role):
    """Reserve a frame-specific move once. A lost response never authorizes a second move."""
    if not isinstance(op.position, panels.Direction) or op.target not in (None, "rex"):
        raise ValueError("position_target_invalid")
    if not op.epoch or not op.frame:
        raise ValueError("frame_required")
    head, data = session.snapshot()
    p = panels._block(data, op.block)
    ticket = p.get("rex", {})
    if (ticket.get("status") != "created" or p["target"] != "rex"
            or p.get("movement", {}).get("status") == "in_doubt"):
        raise ValueError("rex_placement_unconfirmed")
    if head.epoch != op.epoch:
        raise ValueError("revision_changed")
    requested = op.position.model_dump()
    prior = panels.inspect(session, op.block, role=role)
    if prior["frame"] != op.frame or not prior["visible"] or prior["display"] != ticket["child"]:
        raise ValueError("rex_redraw_required")
    if "position" not in prior["actions"] or prior["focus"]:
        raise ValueError("action_unavailable")
    try:
        tab = _layout(session.client, op.block, ticket)
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError("rex_placement_unconfirmed") from None

    def claim(data, head, now):
        p = panels._block(data, op.block)
        seen = panels._presence(session, head, p)
        view = panels._project(session, data, head, p, role, seen.get("width", 80), seen.get("height", 20), now)
        if (p.get("rex") != ticket or op.frame != view["frame"] or view["focus"]
                or "position" not in view["actions"] or not view["visible"]):
            raise ValueError("frame_changed")
        p["movement"] = {"request": key([op.frame, requested]), "status": "in_doubt", "at": now}
        return p["movement"]

    movement = session.apply(claim, expected=op.epoch)
    try:
        if _layout(session.client, op.block, ticket) != tab:
            raise ValueError("rex_anchor_changed")
        _move(ticket, op.position)
        if _layout(session.client, op.block, ticket) != tab:
            raise ValueError("rex_anchor_changed")
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return panels.inspect(session, op.block, role=role)

    def record(data, head, now):
        p = panels._block(data, op.block)
        if p.get("movement") != movement or p.get("rex") != ticket:
            raise ValueError("rex_placement_changed")
        p.update(position=requested, movement=movement | {"status": "accepted"})

    session.apply(record, expected=op.epoch)
    return panels.inspect(session, op.block, role=role)
