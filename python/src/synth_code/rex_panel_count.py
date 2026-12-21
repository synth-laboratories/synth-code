"""Report run-owned companion blocks in the local Rex inventory."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from concurrent.futures import Future
from contextlib import closing
from enum import StrEnum
from hashlib import sha256
from itertools import islice
import json
import logging
import os
import sqlite3
import subprocess

from .limits import LIMITS
from .rex_lua import RexLuaRefused, _scope
from .rex_protocol import OSC7577_TOKEN_ENV

__all__ = [
    "RexPanelCount", "RexPanelStatus", "RexProbeFault", "live_panels", "probe_fault",
    "remember_panel", "rex_environment",
]

_REFRESH_SECONDS = LIMITS.rex_panel_count_refresh_seconds
_RECEIPTS_MAX = LIMITS.rex_panel_count_receipts_max
_OWNING_SESSIONS_MAX = LIMITS.rex_panel_count_owning_sessions_max
_SQLITE_TIMEOUT_SECONDS = LIMITS.rex_panel_count_sqlite_timeout_seconds


class RexPanelStatus(StrEnum):
    # Rex could not be reached or read: the footer says "no Rex", the log says why.
    NO_REX = "no_rex"


class RexProbeFault(StrEnum):
    """Why the read-only Rex inventory probe found no Rex."""

    NOT_INSTALLED = "rex_not_installed"
    UNREACHABLE = "rex_unreachable"
    TIMEOUT = "rex_timeout"
    INVALID = "rex_inventory_invalid"
    STATE = "rex_panel_state_unreadable"


# Pane-scoped Rex variables that must not steer a read-only inventory call.
# REX_SERVER is kept: under a launcher with its own HOME it is the only way to
# find the server the user's pane belongs to.
_SCRUBBED_VARIABLES = frozenset({"REX_BLOCK", OSC7577_TOKEN_ENV})


def rex_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """Environment for read-only Rex calls: inherited, minus pane-scoped selectors."""
    return {key: value for key, value in environ.items() if key not in _SCRUBBED_VARIABLES}


def probe_fault(error: BaseException) -> RexProbeFault:
    if isinstance(error, FileNotFoundError):
        return RexProbeFault.NOT_INSTALLED
    if isinstance(error, subprocess.TimeoutExpired):
        return RexProbeFault.TIMEOUT
    if isinstance(error, subprocess.CalledProcessError):
        return RexProbeFault.UNREACHABLE
    if isinstance(error, (ValueError, KeyError, TypeError)):
        return RexProbeFault.INVALID
    return RexProbeFault.STATE


def _directory(client):
    return client.state / "rex-panels" / sha256(client.run.encode()).hexdigest()


def remember_panel(client, session: str, block: str) -> None:
    """Retain the exact pane identity of a successful companion split."""
    session, block = _scope(session, block)
    directory = _directory(client) / session
    directory.mkdir(parents=True, exist_ok=True)
    (directory / block).touch(exist_ok=True)


def _bounded(rows):
    found = tuple(islice(iter(rows), _RECEIPTS_MAX + 1))
    if len(found) > _RECEIPTS_MAX:
        raise ValueError("rex_panel_receipt_limit")
    return found


def _owned(client) -> dict[str, set[str]]:
    panels = defaultdict(set)

    def retain(session: str, block: str) -> None:
        session, block = _scope(session, block)
        panels[session].add(block)

    for path in _bounded(_directory(client).glob("session:*/block:*")):
        retain(path.parent.name, path.name)
    journal = (client.state / "journal.sqlite").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(journal, uri=True, timeout=_SQLITE_TIMEOUT_SECONDS)) as db:
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='rex_effects'").fetchone():
            rows = db.execute(
                """SELECT json_extract(target,'$.target.session_id'), block_id FROM rex_effects
                   WHERE run=? AND phase='succeeded' AND block_id IS NOT NULL LIMIT ?""",
                (client.run, _RECEIPTS_MAX + 1),
            )
            for session, block in _bounded(rows):
                retain(session, block)
    for path in _bounded((client.state / "research-jobs").glob("*/rex-block.json")):
        request = json.loads(path.with_name("request.json").read_bytes())
        if request["run"] == client.run:
            receipt = json.loads(path.read_bytes())
            retain(receipt["session_id"], receipt["block_id"])
    if len(panels) > _OWNING_SESSIONS_MAX:
        raise ValueError("rex_panel_session_limit")
    return panels


def live_panels(client, environ: Mapping[str, str] | None = None) -> list[dict[str, str]]:
    """Intersect durable companion ownership with verified local Rex blocks."""
    environment = rex_environment(os.environ if environ is None else environ)

    def rex(*arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["rex", "--autostart=false", *arguments], env=environment,
            capture_output=True, text=True, timeout=LIMITS.rex_view_cli_timeout_seconds,
            check=False,
        )

    owned = _owned(client)
    if not owned:
        inventory = rex("ls", "--json")
        inventory.check_returncode()
        inventory_data = json.loads(inventory.stdout)
        if not isinstance(inventory_data, dict) or not isinstance(inventory_data.get("sessions"), list):
            raise ValueError("rex_session_inventory_invalid")
        return []
    live = []
    for session, blocks in sorted(owned.items()):
        result = rex("block", "ls", "-s", session, "-q", "--short=false")
        if result.returncode == 3:
            # Rex uses 3 when this explicit session no longer exists.
            continue
        result.check_returncode()
        observed = {_scope(session, block)[1] for block in result.stdout.splitlines()}
        live.extend(
            {"session_id": session, "block_id": block}
            for block in sorted(blocks & observed)
        )
    return live


class RexPanelCount:
    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        self.environ = environ
        self.pending: Future[list[dict[str, str]]] | None = None
        self.refresh_at = 0.0
        self.value: int | RexPanelStatus | None = None
        self.fault: RexProbeFault | None = None

    def update(self, client, submit, now: float) -> int | RexPanelStatus | None:
        if self.pending is not None and self.pending.done():
            try:
                self.value = len(self.pending.result())
                self.fault = None
            except (
                OSError, ValueError, KeyError, TypeError, RexLuaRefused, sqlite3.Error,
                subprocess.SubprocessError,
            ) as error:
                fault = probe_fault(error)
                if fault != self.fault:
                    # No Rex installed is the normal case outside Rex: log it quietly.
                    level = logging.INFO if fault is RexProbeFault.NOT_INSTALLED else logging.WARNING
                    logging.getLogger(__name__).log(
                        level, "rex_panel_count_no_rex run=%s code=%s stage=rex_inventory cause=%s",
                        client.run, fault.value, type(error).__name__,
                    )
                self.value, self.fault = RexPanelStatus.NO_REX, fault
            self.pending = None
            self.refresh_at = now + _REFRESH_SECONDS
        if self.pending is None and now >= self.refresh_at:
            self.pending = submit(live_panels, client, self.environ)
        return self.value

    def wait_ms(self, now: float) -> int | None:
        # Outside Rex, retry discovery on the next interaction without waking an idle terminal.
        if self.pending is not None or self.fault is RexProbeFault.NOT_INSTALLED:
            return None
        return max(0, round((self.refresh_at - now) * 1000))
