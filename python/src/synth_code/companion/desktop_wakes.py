"""When an agent wakes by itself next, for the lines above the message box. The runtime keeps the times (`src/wakes.rs`)."""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from collections.abc import Collection, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any, Final

from ..agent_labels import woken_by_label

from .desktop_watch import monitor_rows, short_description

__all__ = ("desktop_timers", "wake_label", "wake_now", "wakes_due", "woke_words")

_LOG = logging.getLogger(__name__)
_WAITED: Final = re.compile(r"approval\.pending>(\d+)(min|m|s|h)")
_UNITS: Final = {"min": "min", "m": "min", "s": "s", "h": "h"}
_SIGNALS: Final = {
    "job.failed": "Job failed", "job.settled": "Job finished", "source.registered": "New source",
    "glyph.source.registered": "New data stream", "agent.message": "Manager request", "delegation.settled": "Subagent result",
}
_DUE: Final = (
    "SELECT role, key, due_ms FROM wakes WHERE run = ? AND state IN ('live', 'armed') AND due_ms >= ? ORDER BY due_ms LIMIT 16"
)


def _clock_labels(db: sqlite3.Connection, run: str, keys: list[str]) -> dict[str, str]:
    """Read only the displayed clocks. Older journals have keys but no descriptions."""
    if not keys or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='temper_descriptions'").fetchone():
        return {}
    slots = ",".join("?" for _ in keys)
    rows = db.execute(
        f"SELECT item_key, description FROM temper_descriptions WHERE run=? AND kind='wake' AND item_key IN ({slots})",
        (run, *keys),
    )
    return {key: short_description(description) for key, description in rows}


def wakes_due(state: Path, run: str, now_ms: int | None = None) -> list[dict[str, Any]]:
    """The times that are still to come. A journal without them, or one that is busy, gives no line."""
    return desktop_timers(state, run, now_ms)["wakes"]


def desktop_timers(state: Path, run: str, now_ms: int | None = None) -> dict[str, list[dict[str, Any]]]:
    """Project live clocks and file or job monitors from one read-only journal snapshot."""
    now = round(time.time() * 1000) if now_ms is None else now_ms
    journal = Path(state) / "journal.sqlite"
    result: dict[str, list[dict[str, Any]]] = {"wakes": [], "monitors": []}
    if not journal.is_file():
        return result
    try:
        with closing(sqlite3.connect(f"{journal.resolve().as_uri()}?mode=ro", uri=True, timeout=0.3)) as db:
            db.execute("BEGIN")
            result["monitors"] = monitor_rows(db, run)
            rows = db.execute(_DUE, (run, now)).fetchall()
            labels = _clock_labels(db, run, [f"{role}:{key}" for role, key, _ in rows])
            result["wakes"] = [
                {"role": role, "key": key, "due_ms": due, "label": labels.get(f"{role}:{key}") or wake_label(key)}
                for role, key, due in rows
            ]
    except (sqlite3.Error, OSError) as error:
        _LOG.warning("desktop timers not read: run=%s cause=%s", run, error)
    return result


def wake_label(key: str) -> str:
    """Why the agent wakes, in words. An empty one has no reason beyond its time."""
    kind, _, rest = key.partition(":")
    if kind == "cadence":
        return "Check-in"
    if kind == "monitor" and rest:
        return f"Monitor · {rest}"
    if kind == "signal" and rest:
        if waited := _WAITED.fullmatch(rest):
            return f"Approval waiting > {waited[1]} {_UNITS[waited[2]]}"
        return _SIGNALS.get(rest) or rest.replace(":", " · ").replace(".", " ").replace("_", " ").capitalize()
    return "" if key in {"wake", "deadline"} else key.replace("_", " ").replace("-", " ").strip().capitalize()


def woke_words(fired: Mapping[str, Any]) -> str | None:
    """The row of a wake of Core that came with its time, or before it by the person's press. None for any other."""
    if fired.get("role") != "core" or "deadline" not in fired["trigger"]:
        return None
    return " · ".join(filter(None, ("Core woke", wake_label(fired["key"]), woken_by_label(fired["trigger"]))))


def wake_now(
    client: Any,
    args: Mapping[str, Any],
    *,
    allowed_roles: Collection[str] | None = None,
    runtime_roles: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Bring a pending deadline wake forward for Core or a named side agent."""
    keys = set(args)
    if "epoch" not in keys or not keys.issubset({"epoch", "role", "key"}):
        raise ValueError("invalid_arguments")
    raw_role = args.get("role")
    if raw_role is None:
        role = "core"
    elif isinstance(raw_role, str) and raw_role.strip():
        role = raw_role.strip()
    else:
        raise ValueError("invalid_arguments")
    if role != "core" and allowed_roles is not None and role not in allowed_roles:
        raise ValueError("side_agent_unavailable")
    key = args.get("key")
    if role == "core":
        if not isinstance(key, str) or not key:
            raise ValueError("invalid_arguments")
        client.send("wake.fire_now", role="core", key=key)
        # A successful RPC has already committed wake.fired. The caller owns the
        # pending label. Returning it as a final notice would outlive the turn.
        return {"status": ""}
    if key is not None and (not isinstance(key, str) or not key):
        raise ValueError("invalid_arguments")
    target_role = (runtime_roles or {}).get(role, role)
    payload: dict[str, Any] = {"role": target_role}
    if key:
        payload["key"] = key
    client.send("wake.fire_now", **payload)
    return {"status": ""}
