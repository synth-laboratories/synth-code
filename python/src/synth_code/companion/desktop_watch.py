"""Desktop helpers for wakes, monitors, swarms projection, and explicit /swarm parsing."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from ..agent_labels import NODE_LABELS

__all__ = (
    "KNOWN_SWARM_HARNESSES",
    "TEMPER_DESCRIPTION_MAX_WORDS",
    "classify_wake",
    "desktop_swarms",
    "parse_swarm_slash",
    "read_active_monitors",
    "read_active_wakes",
    "short_description",
)

KNOWN_SWARM_HARNESSES: tuple[str, ...] = ("opencode", "mirror", "codex", "claude")
TEMPER_DESCRIPTION_MAX_WORDS = 7


def short_description(text: Any, *, max_words: int = TEMPER_DESCRIPTION_MAX_WORDS) -> str:
    """Return a clean plain-text UI description capped at `max_words` words (default 7)."""
    if not isinstance(text, str):
        return ""
    words = text.strip().split()
    if not words:
        return ""
    return " ".join(words[: max(1, max_words)])


def _load_temper_descriptions(conn: sqlite3.Connection, run: str, kind: str) -> dict[str, str]:
    try:
        rows = conn.execute(
            "SELECT item_key, description FROM temper_descriptions WHERE run = ? AND kind = ?",
            (run, kind),
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {str(k): short_description(str(v)) for k, v in rows if k and v}

_APPROVAL_PENDING_RE = re.compile(r"^approval\.pending>(\d+)\s*(min|m|sec|s|hr|h)$", re.IGNORECASE)
_SLEEP_CMD_RE = re.compile(r"^\s*sleep\s+(\d+(?:\.\d+)?)\s*$")
_UNIT_LABELS = {"m": "min", "min": "min", "s": "sec", "sec": "sec", "h": "hr", "hr": "hr"}
_SIGNAL_LABELS: dict[str, str] = {
    "job.failed": "Job failed",
    "job.settled": "Job finished",
    "turn.settled:core": "Core finished",
    "source.monitorable": "New source",
    "glyph.source.registered": "New data stream",
    "source.registered": "Source registered",
    "glyph.paired_exception": "Paired exception",
    "panel.stale": "Panel stale",
    "agent.message": "Manager request",
    "delegation.settled": "Subagent result",
}


def _parse_iso_ts(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return None


def _member_word(state: str) -> str:
    """Map runtime or swarm state strings to the concise terminal/desktop standing word."""
    from synth_code_plugins.subagents.agent_rows import standing_of

    label = NODE_LABELS.get(state, state.replace("_", " ").capitalize())
    standing = standing_of(label)
    return standing.value if standing is not None else label


def _format_signal_label(raw_signal: str) -> str:
    sig = raw_signal.removeprefix("signal:").strip()
    if not sig:
        return "Signal wakeup"
    if match := _APPROVAL_PENDING_RE.match(sig):
        amount, raw_unit = match.group(1), match.group(2).lower()
        return f"Approval waiting > {amount} {_UNIT_LABELS.get(raw_unit, raw_unit)}"
    if sig in _SIGNAL_LABELS:
        return _SIGNAL_LABELS[sig]
    if sig.startswith("user.asked:"):
        target = sig.split(":", 1)[1].strip()
        return f"Asked {target.capitalize()}" if target else "User question"
    cleaned = sig.replace(":", " · ").replace(".", " ").replace("_", " ").strip()
    return cleaned[0].upper() + cleaned[1:] if cleaned else "Signal wakeup"


def classify_wake(role: str, key: str, raw_cond: Any = None) -> tuple[str, str]:
    """Return `(kind, summary)` with plain human-readable labels for active wakes."""
    cond: dict[str, Any] = {}
    if isinstance(raw_cond, Mapping):
        cond = dict(raw_cond)
    elif isinstance(raw_cond, str):
        try:
            parsed = json.loads(raw_cond)
            if isinstance(parsed, dict):
                cond = parsed
        except ValueError:
            cond = {}

    cond_kind = str(cond.get("kind") or "").strip().lower()
    cleaned_key = str(key or "").strip()
    lower_key = cleaned_key.lower()

    if lower_key.startswith("signal:") or cond_kind == "signal":
        return "signal", _format_signal_label(cleaned_key)

    if lower_key == "cadence" or lower_key.startswith("cadence:") or cond_kind == "cadence":
        return "cadence", "Check-in"

    if lower_key.startswith("monitor:") or cond_kind == "monitor":
        monitor_id = (
            cleaned_key.split(":", 1)[1].strip()
            if ":" in cleaned_key
            else str(cond.get("monitor_id") or cond.get("id") or "").strip()
        )
        return "monitor", (f"Monitor · {monitor_id}" if monitor_id else "Monitor")

    if lower_key in {"sleep", "shell-sleep"} or cond_kind in {"sleep", "shell_sleep"}:
        return "sleep", "Sleeping"

    if cleaned_key and lower_key not in {"wake", "deadline"}:
        pretty = cleaned_key.replace("_", " ").replace("-", " ").strip()
        return "deadline", f"Scheduled wakeup · {pretty}"
    return "deadline", "Scheduled wakeup"


def read_active_wakes(client: Any, events: Any = ()) -> list[dict[str, Any]]:
    """Read live Temper deadline/signal/cadence/monitor wakes from journal.sqlite plus shell sleep fallback."""
    wakes: list[dict[str, Any]] = []
    now_ms = int(time.time() * 1000)
    state = getattr(client, "state", None)
    if state is not None:
        db_path = Path(state) / "journal.sqlite"
        if db_path.is_file():
            conn = None
            descs: dict[str, str] = {}
            try:
                conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.3)
                rows = conn.execute(
                    "SELECT role, key, condition, state, due_ms FROM wakes "
                    "WHERE run = ? AND state IN ('live', 'armed') AND due_ms IS NOT NULL "
                    "ORDER BY due_ms ASC",
                    (client.run,),
                ).fetchall()
                descs = _load_temper_descriptions(conn, str(client.run), "wake")
            except (sqlite3.Error, OSError):
                rows = []
            finally:
                if conn is not None:
                    conn.close()
            for role, key, raw_cond, _st, due_ms in rows:
                if not isinstance(due_ms, int) or due_ms < now_ms - 2000:
                    continue
                role_str = str(role or "core")
                key_str = str(key or "wake")
                wake_kind, summary = classify_wake(role_str, key_str, raw_cond)
                desc = descs.get(f"{role_str}:{key_str}") or short_description(summary)
                wakes.append({
                    "role": role_str,
                    "key": key_str,
                    "due_ms": due_ms,
                    "kind": wake_kind,
                    "summary": summary,
                    "label": desc or summary,
                    "description": desc,
                })

    # Shell-sleep fallback is scoped to subagents only; Core schedules native wakes via `schedule_wake`.
    existing_roles = {w["role"] for w in wakes}
    if events:
        turn_roles: dict[str, str] = {}
        finished_calls: set[str] = set()
        sleep_calls: dict[str, tuple[str, int, float]] = {}
        for ev in events:
            ekind = ev.get("kind")
            payload = ev.get("payload") or {}
            turn_id = ev.get("turn") or payload.get("id")
            if ekind in {"turn.reserved", "turn.started", "turn.finished"} and isinstance(turn_id, str):
                rname = payload.get("role")
                if isinstance(rname, str) and rname:
                    turn_roles[turn_id] = rname
            if ekind == "tool.settled" and isinstance(payload.get("call_id"), str):
                finished_calls.add(payload["call_id"])
            elif ekind == "step.answered":
                role_name = payload.get("role") or (turn_roles.get(turn_id) if isinstance(turn_id, str) else None) or ev.get("actor")
                if not isinstance(role_name, str) or not role_name or role_name in {"core", "manager", "side", "advisor", "visualizer"}:
                    continue
                ts_sec = _parse_iso_ts(ev.get("at"))
                started_ms = int(ts_sec * 1000) if ts_sec is not None else now_ms
                for fc in payload.get("function_calls") or ():
                    if not isinstance(fc, dict):
                        continue
                    cid = fc.get("call_id")
                    if not isinstance(cid, str):
                        continue
                    raw_args = fc.get("arguments")
                    try:
                        parsed = json.loads(raw_args) if isinstance(raw_args, str) else {}
                    except ValueError:
                        parsed = {}
                    if not isinstance(parsed, dict):
                        continue
                    secs = None
                    argv = parsed.get("argv")
                    cmd = parsed.get("command")
                    if isinstance(argv, list) and len(argv) == 2 and argv[0] == "sleep":
                        try:
                            secs = float(argv[1])
                        except (TypeError, ValueError):
                            secs = None
                    elif isinstance(cmd, str):
                        match = _SLEEP_CMD_RE.match(cmd)
                        if match:
                            secs = float(match.group(1))
                    if secs is not None and 2.0 <= secs <= 7200.0:
                        sleep_calls[cid] = (role_name, started_ms, secs)
        for cid, (role_name, started_ms, secs) in sleep_calls.items():
            if cid in finished_calls or role_name in existing_roles:
                continue
            due_ms = started_ms + int(secs * 1000)
            if due_ms > now_ms:
                label = f"Sleeping ({round(secs)}s)"
                wakes.append({
                    "role": role_name,
                    "key": "shell-sleep",
                    "due_ms": due_ms,
                    "kind": "sleep",
                    "summary": label,
                    "label": label,
                    "description": short_description(label),
                })
                existing_roles.add(role_name)
    return wakes


def read_active_monitors(client: Any) -> list[dict[str, Any]]:
    """Read active runtime monitors for the current run from journal.sqlite (`monitors_v1`)."""
    state = getattr(client, "state", None)
    if state is None:
        return []
    db_path = Path(state) / "journal.sqlite"
    if not db_path.is_file():
        return []
    try:
        with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.3)) as conn:
            return monitor_rows(conn, client.run)
    except (sqlite3.Error, OSError):
        return []


def monitor_rows(conn: sqlite3.Connection, run: str) -> list[dict[str, Any]]:
    """Read the same run as the timers above the composer, even when projects share a journal."""
    try:
        rows = conn.execute(
            "SELECT m.id, m.owner_role, m.spec, m.state, m.approval, COALESCE(c.paused, 0) "
            "FROM monitors_v1 m "
            "LEFT JOIN monitor_control_v1 c ON c.run = m.run AND c.id = m.id "
            "WHERE m.run = ? ORDER BY m.id",
            (run,),
        ).fetchall()
    except sqlite3.Error:
        # Older journals have no monitors table.
        return []
    if not rows:
        return []
    descs = _load_temper_descriptions(conn, run, "monitor")
    monitors: list[dict[str, Any]] = []
    for mid, owner_role, raw_spec, raw_state, approval, paused_flag in rows:
        try:
            spec = json.loads(raw_spec) if isinstance(raw_spec, str) else {}
        except (ValueError, RecursionError):
            spec = {}
        if not isinstance(spec, dict):
            spec = {}
        try:
            st = json.loads(raw_state) if isinstance(raw_state, str) else {}
        except (ValueError, RecursionError):
            st = {}
        if not isinstance(st, dict):
            st = {}
        src = spec.get("source") if isinstance(spec.get("source"), dict) else {}
        cond = spec.get("condition") if isinstance(spec.get("condition"), dict) else {}
        src_type = str(src.get("type") or "").replace("_", " ").strip()
        src_target = str(src.get("id") or src.get("path") or src.get("name") or "").strip()
        cond_type = str(cond.get("type") or "").replace("_", " ").strip()
        parts: list[str] = []
        if src_type and src_target:
            parts.append(f"{src_type} {src_target}")
        elif src_target or src_type:
            parts.append(src_target or src_type)
        if cond_type:
            parts.append(f"when {cond_type}")
        paused = bool(paused_flag)
        status = "paused" if paused else ("pending" if str(approval or "") not in ("approved", "") else "running")
        fire_count = st.get("fire_count") if type(st.get("fire_count")) is int else 0
        mid_str = str(mid)
        summary = " · ".join(parts)
        desc = descs.get(mid_str) or short_description(spec.get("description") or summary or mid_str)
        monitors.append({
            "id": mid_str,
            "owner": str(owner_role or "core"),
            "status": status,
            "label": mid_str,
            "description": desc,
            "summary": summary,
            "fire_count": fire_count,
            "paused": paused,
        })
    return monitors


def desktop_swarms(events: Any, client: Any = None, workspace: str | None = None) -> list[dict[str, Any]]:
    """Read local dispatch facts, Temper DAGs, and Jesterky native-harness swarm progress."""
    rows: dict[str, dict[str, Any]] = {}
    by_turn: dict[str, str] = {}
    for event in events:
        data = event["payload"]
        kind, turn = event["kind"], event.get("turn")
        if kind == "turn.reserved" and data.get("role") == "swarm-dispatch":
            uid = "dispatch-" + str(event["seq"])
            by_turn[turn or data["id"]] = uid
            rows[uid] = {
                "id": uid,
                "name": f"Swarm dispatch #{event['seq']}",
                "group": "swarm",
                "status": "Dispatching",
            }
        elif kind == "turn.finished" and turn in by_turn:
            state = data["outcome"]["kind"]
            rows[by_turn[turn]]["status"] = "Dispatched" if state == "completed" else _member_word(state)
        elif (
            kind == "source.fact"
            and data.get("source") == "native-swarms"
            and data.get("dialect") == "swarms"
            and data.get("kind") == "swarms.result.recorded"
        ):
            body = data.get("payload", {}).get("summary")
            if not isinstance(body, str) or len(body) > 65536:
                continue
            try:
                record = json.loads(body)
            except (ValueError, RecursionError):
                continue
            if not isinstance(record, dict):
                continue
            remote, state = record.get("remote_run"), record.get("state")
            if not isinstance(remote, str) or not remote or not isinstance(state, str):
                continue
            if not state.replace("_", "").isalpha() or len(state) > 32:
                continue
            uid = "swarm-" + str(event.get("cause") or event["seq"])
            rows[uid] = {
                "id": uid,
                "name": f"Swarm #{event['seq']}",
                "group": "swarm",
                "status": _member_word(state),
            }
    out = list(rows.values())[-16:]
    if client is not None:
        try:
            from ..jesterky_swarms import swarms_for_desktop

            state_dir = Path(client.state) if getattr(client, "state", None) else None
            out.extend(swarms_for_desktop(state_dir, workspace, getattr(client, "run", None)))
        except (ImportError, OSError, ValueError, RuntimeError) as err:
            logging.getLogger(__name__).debug("jesterky swarms projection skipped: %s", err)
    return out


def _refusal(error: str, status: str, *, harness: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": False,
        "refused": True,
        "error": error,
        "known_harnesses": list(KNOWN_SWARM_HARNESSES),
        "status": status,
    }
    if harness is not None:
        payload["harness"] = harness
    return payload


def parse_swarm_slash(name: str, rest: str) -> dict[str, Any]:
    """Parse `/swarm`, `/temper`, or `/jesterky` with explicit `harness[:model]` syntax."""
    cmd = str(name or "swarm").strip().lower()
    raw = str(rest or "").strip()
    parts = raw.split() if raw else []

    head = parts[0].lower() if parts else ""
    if not parts or head in {"status", "list", "harnesses"}:
        return {"action": "status"}

    if head == "cancel":
        if len(parts) < 2 or not parts[1].strip():
            return {
                "action": "refuse",
                "response": _refusal("missing_swarm_id", "Usage: /swarm cancel <swarm_id>"),
            }
        return {"action": "cancel", "swarm_id": parts[1].strip()}

    usage = "Usage: /swarm [temper|jesterky] <harness>[:<model>] <goal>"
    command_text = f"{cmd} {raw}" if cmd in {"temper", "jesterky"} else raw
    try:
        from ..swarm_request import SwarmError, parse_swarm_command
    except ImportError:
        return {
            "action": "refuse",
            "response": _refusal("swarms_unavailable", "Swarms are not available in this edition"),
        }
    try:
        parsed = parse_swarm_command(command_text)
    except SwarmError as error:
        spec_harness: str | None = None
        if error.code in {"unknown_harness", "invalid_model", "empty_goal"}:
            words = command_text.split()
            if words and words[0].lower() in {"temper", "jesterky"}:
                words = words[1:]
            if words:
                spec_harness = words[0].split(":", 1)[0].strip()
        if error.code == "unknown_harness":
            status = f"Unknown swarm harness '{spec_harness}'. Known harnesses: {', '.join(KNOWN_SWARM_HARNESSES)}. {usage}"
        elif error.code == "missing_harness":
            status = f"Missing harness. Known harnesses: {', '.join(KNOWN_SWARM_HARNESSES)}. {usage}"
        elif error.code == "empty_goal":
            status = f"Missing swarm goal. {usage}"
        else:
            status = f"{error.detail}. {usage}"
        return {
            "action": "refuse",
            "response": _refusal(error.code, status, harness=spec_harness),
        }

    return {
        "action": "launch",
        "kind": parsed.kind.value,
        "harness": parsed.choice.harness.value,
        "model": parsed.choice.model,
        "goal": parsed.goal,
    }
