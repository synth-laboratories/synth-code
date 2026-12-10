"""Report run-owned companion blocks in the local Rex inventory."""

from __future__ import annotations

from collections import defaultdict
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

__all__ = ["RexPanelCount", "RexPanelStatus", "live_panels", "remember_panel"]

_REFRESH_SECONDS = LIMITS.rex_panel_count_refresh_seconds
_RECEIPTS_MAX = LIMITS.rex_panel_count_receipts_max
_OWNING_SESSIONS_MAX = LIMITS.rex_panel_count_owning_sessions_max
_SQLITE_TIMEOUT_SECONDS = LIMITS.rex_panel_count_sqlite_timeout_seconds


class RexPanelStatus(StrEnum):
    UNAVAILABLE = "unavailable"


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


def live_panels(client) -> list[dict[str, str]]:
    """Intersect durable companion ownership with verified local Rex blocks."""
    environment = {
        key: value for key, value in os.environ.items() if key not in {"REX_BLOCK", "REX_SERVER"}
    }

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
    def __init__(self) -> None:
        self.pending: Future[list[dict[str, str]]] | None = None
        self.refresh_at = 0.0
        self.value: int | RexPanelStatus | None = None
        self.fault: str | None = None

    def update(self, client, submit, now: float) -> int | RexPanelStatus | None:
        if self.pending is not None and self.pending.done():
            try:
                self.value = len(self.pending.result())
                self.fault = None
            except (
                OSError, ValueError, KeyError, TypeError, RexLuaRefused, sqlite3.Error,
                subprocess.SubprocessError,
            ) as error:
                fault = type(error).__name__
                if fault != self.fault:
                    logging.getLogger(__name__).warning(
                        "rex_panel_count_unavailable run=%s error=%s", client.run, fault
                    )
                self.value, self.fault = RexPanelStatus.UNAVAILABLE, fault
            self.pending = None
            self.refresh_at = now + _REFRESH_SECONDS
        if self.pending is None and now >= self.refresh_at:
            self.pending = submit(live_panels, client)
        return self.value

    def wait_ms(self, now: float) -> int | None:
        if self.pending is not None:
            return None
        return max(0, round((self.refresh_at - now) * 1000))
