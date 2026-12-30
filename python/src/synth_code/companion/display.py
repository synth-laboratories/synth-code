"""Rex and standalone text adapters. A durable claim precedes the physical split."""
from __future__ import annotations

import io
import os
import shutil
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from .. import rex_panels
from ..client import Rejected
from ..limits import LIMITS
from ..rex_actions import RexActionRefused
from ..rex_layers import RexLayerClient, RexLayerError, RexTransportError
from ..rex_protocol import ProgramStatus, capture_osc7577_token
from ..rex_scope import rex_client
from ..tty_modes import LEAVE_SECONDS_MAX, RESTORE_SIGNALS, SYNC_OUTPUT_END
from . import panels
from .state import Session
from .storage import key

_ALT_SCREEN_ENTER = "\x1b[?1049h\x1b[?25l"
_ALT_SCREEN_LEAVE = "\x1b[?25h\x1b[?1049l"
_ALT_SCREEN_LEAVE_BYTES = SYNC_OUTPUT_END + _ALT_SCREEN_LEAVE.encode("ascii")


def _server() -> str | None:
    """The Rex server that shows this terminal. Nothing here talks to any other server."""
    return os.environ.get("REX_SERVER")


def _client() -> RexLayerClient:
    return rex_client(_server())


def _anchor(client) -> dict[str, str]:
    block = os.environ.get("REX_BLOCK")
    if not block:
        raise ValueError("rex_unavailable")
    return rex_panels.anchor_of(_client(), block).to_json()


def place(session, report):
    name = report["block"]
    if report["target"] != "rex" or report["visible"]:
        return report
    direction = (report.get("position") or {}).get("direction")
    try:
        anchor, rex = _anchor(session.client), _client()
        side = rex_panels.default_side(rex) if direction is None else rex_panels.Side(direction)
        receipt = rex_panels.place(session, name, rex_panels.display_command(session, name), rex_panels.Anchor(**anchor), rex, side, report["epoch"],
                                   server=_server(),
                                   unchanged=lambda: _anchor(session.client) == anchor)
    except (OSError, ValueError, KeyError, RexLayerError) as error:
        _, data = session.snapshot()
        claimed = panels._block(data, name).get("rex")
        cause = error.payload() if isinstance(error, (RexActionRefused, RexLayerError)) else {"code": str(error)}
        return report | {"physical": "in_doubt" if claimed else "unavailable", "refusal": cause,
                         "fallback": report["requested"]["labels"]}
    return panels.inspect(session, name) | {"physical": receipt["status"], "child": receipt["child"]}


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


def _passing(error: Exception) -> bool:
    """A slow engine, a slow Rex or another writer that was first. Nothing about the panel itself has changed."""
    if isinstance(error, Rejected):
        return isinstance(error.refusal, dict) and error.refusal.get("retryable") is True
    return isinstance(error, (OSError, RexTransportError)) or str(error) in ("session_busy", "concurrent_edit")


def _stream_fd(stream) -> int | None:
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
        return None
    return fd if isinstance(fd, int) and fd >= 0 else None


@contextmanager
def _display_signal_restore(restore_async: Callable[[], None], restore_sync: Callable[[], None]) -> Iterator[None]:
    """Restore alt-screen and cursor on SIGINT/SIGTERM and other fatal signals, matching tty_modes."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def on_fatal(signum: int, _frame: object) -> None:
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.setitimer(signal.ITIMER_REAL, LEAVE_SECONDS_MAX)
        restore_async()
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    def on_sigint(_signum: int, _frame: object) -> None:
        restore_sync()
        raise KeyboardInterrupt

    previous: dict[int, object] = {}
    for signum in RESTORE_SIGNALS:
        previous[signum] = signal.signal(signum, on_fatal)
    previous[signal.SIGINT] = signal.signal(signal.SIGINT, on_sigint)
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def follow(session: Session, name: str, stream=None, *, once=False, sleep=time.sleep, clock=time.monotonic):
    stream = stream or sys.stdout
    previous = None
    terminal = stream.isatty()
    fd = _stream_fd(stream) if terminal else None
    program = child = slow_since = None
    handoff = clock() + LIMITS.rex_panel_claim_seconds
    in_alt_screen = False
    handoff_rex = False

    def restore_async() -> None:
        nonlocal in_alt_screen
        if not in_alt_screen:
            return
        in_alt_screen = False
        if fd is not None:
            try:
                os.write(fd, _ALT_SCREEN_LEAVE_BYTES)
                return
            except OSError:
                return
        try:
            stream.write(_ALT_SCREEN_LEAVE)
            stream.flush()
        except (OSError, ValueError):
            pass

    def restore_sync() -> None:
        nonlocal in_alt_screen
        if not in_alt_screen:
            return
        in_alt_screen = False
        try:
            stream.write(_ALT_SCREEN_LEAVE)
            stream.flush()
        except (OSError, ValueError):
            if fd is not None:
                try:
                    os.write(fd, _ALT_SCREEN_LEAVE_BYTES)
                except OSError:
                    pass

    with _display_signal_restore(restore_async, restore_sync) if terminal else _noop_context():
        if terminal:
            capture_osc7577_token()
            stream.write(_ALT_SCREEN_ENTER)
            stream.flush()
            in_alt_screen = True
        try:
            while True:
                try:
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
                                if once or clock() >= handoff:
                                    raise ValueError("rex_block_unconfirmed")
                                sleep(.1)
                                continue
                            program = ProgramStatus.connect(
                                session.client, cwd=session.local.workspace, stream=stream, display_block=name,
                            )
                        if child != os.environ.get("REX_BLOCK"):
                            raise ValueError("rex_anchor_changed")
                        if not once and stream is sys.stdout:
                            restore_sync()
                            handoff_rex = True
                            break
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
                    slow_since = None
                    sleep(.5)
                except (OSError, ValueError, RexLayerError) as error:
                    now = clock()
                    slow_since = now if slow_since is None else slow_since
                    if once or not terminal or not _passing(error) or now - slow_since >= LIMITS.rex_panel_reconnect_seconds:
                        raise
                    stream.write(f"\x1b[{shutil.get_terminal_size((80, 20)).lines};1H\x1b[2KReconnecting")
                    stream.flush()
                    previous = None
                    sleep(.5)
        except KeyboardInterrupt:
            return
        finally:
            if not handoff_rex:
                if program is not None:
                    program.close_cleanly()
                if terminal:
                    restore_sync()
                    if previous:
                        try:
                            panels.detach(session, name, previous)
                        except (ValueError, OSError):
                            pass
    if handoff_rex:
        from . import rex_pane

        try:
            rex_pane.show(session, name, child, _passing)
        finally:
            if program is not None:
                program.close_cleanly()


@contextmanager
def _noop_context() -> Iterator[None]:
    yield

def _layout(session: Session, name: str, ticket) -> rex_panels.Panel:
    """Only the existing foreground anchor and its own visible child are eligible."""
    anchor, rex = ticket["anchor"], _client()
    if _anchor(session.client) != anchor:
        raise ValueError("rex_anchor_changed")
    panel = rex_panels.find_panel(session, rex, name, anchor["session"])
    view = rex.session_view(anchor["session"])
    windows = [w for w in view["windows"] if w["window_id"] == view["active_window_id"]]
    if (panel.seen not in (rex_panels.Seen.SPLIT, rex_panels.Seen.FLOATING) or len(windows) != 1
            or panel.window != view["active_window_id"]):
        raise ValueError("rex_block_unconfirmed")
    if windows[0]["focused_block_id"] != anchor["block"]:
        raise ValueError("rex_focus_changed")
    return panel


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
        tab = _layout(session, op.block, ticket).window
    except (OSError, ValueError, KeyError, TypeError, RexLayerError):
        raise ValueError("rex_placement_unconfirmed") from None

    def claim(data, head, now):
        p = panels._block(data, op.block)
        seen = panels._presence(session, head, p)
        view = panels._project(session, data, head, p, role, seen.get("width", 80), seen.get("height", 20), now, seen.get("first"))
        if (p.get("rex") != ticket or op.frame != view["frame"] or view["focus"]
                or "position" not in view["actions"] or not view["visible"]):
            raise ValueError("frame_changed")
        p["movement"] = {"request": key([op.frame, requested]), "status": "in_doubt", "at": now}
        return p["movement"]

    movement = session.apply(claim, expected=op.epoch)
    try:
        panel = _layout(session, op.block, ticket)
        if panel.window != tab:
            raise ValueError("rex_anchor_changed")
        rex_panels.move(_client(), panel, ticket["anchor"]["block"], rex_panels.Side(op.position.direction))
        if _layout(session, op.block, ticket).window != tab:
            raise ValueError("rex_anchor_changed")
    except (OSError, ValueError, KeyError, TypeError, RexLayerError):
        return panels.inspect(session, op.block, role=role)

    def record(data, head, now):
        p = panels._block(data, op.block)
        if p.get("movement") != movement or p.get("rex") != ticket:
            raise ValueError("rex_placement_changed")
        p.update(position=requested, movement=movement | {"status": "accepted"})

    session.apply(record, expected=op.epoch)
    return panels.inspect(session, op.block, role=role)
