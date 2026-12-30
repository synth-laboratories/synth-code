"""First-class regular subagent helpers and `/subagent` slash command for Synth Code desktop."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ..turn_phase import stop_taken
from .desktop_watch import short_description

__all__ = (
    "enrich_subagent_rows",
    "handle_subagent_slash",
    "subagent_verb",
)

_RUNNING_STATUSES = frozenset({"running", "dispatching", "stopping", "open", "starting", "queued", "pending", "working"})
_DONE_STATUSES = frozenset({"completed", "succeeded", "closed", "done"})
_FAILED_STATUSES = frozenset({
    "failed",
    "refused",
    "blocked",
    "timed out",
    "budget exceeded",
    "errored",
    "status unavailable",
    "stalled",
})
_APPROVAL_STATUSES = frozenset({"approval needed", "awaiting approval", "needs you", "waiting approval"})
_STOPPED_STATUSES = frozenset({"stopped", "cancelled", "canceled", "denied", "superseded", "restarted", "run closed"})
_LIVE_PHASES = frozenset({"running", "awaiting_approval"})


def _read_subagent_descriptions(client: Any) -> dict[str, str]:
    """Load saved 7-word descriptions (`kind = 'subagent'`) from `journal.sqlite`, ignoring absence."""
    state = getattr(client, "state", None)
    run = getattr(client, "run", None)
    if state is None or not run:
        return {}
    db_path = Path(state) / "journal.sqlite"
    if not db_path.is_file():
        return {}
    conn = None
    try:
        conn = sqlite3.connect(f"file:{quote(str(db_path), safe='/:')}?mode=ro", uri=True, timeout=0.3)
        rows = conn.execute(
            "SELECT item_key, description FROM temper_descriptions WHERE run = ? AND kind = ?",
            (str(run), "subagent"),
        ).fetchall()
    except (sqlite3.Error, OSError):
        return {}
    finally:
        if conn is not None:
            conn.close()
    return {str(k): short_description(str(v)) for k, v in rows if k and v}


def subagent_verb(status: Any) -> str:
    """Map a subagent status label to a crisp Grok Build-style action verb."""
    normalized = str(status or "").strip().lower()
    if not normalized or normalized in _RUNNING_STATUSES:
        return "Run"
    if normalized in _APPROVAL_STATUSES:
        return "Needs you"
    if normalized in _STOPPED_STATUSES:
        return "Stopped"
    if normalized in _FAILED_STATUSES or normalized.startswith(("failed", "refused")):
        return "Failed"
    if normalized in _DONE_STATUSES:
        return "Done"
    return str(status).strip().capitalize()


def _resolve_description(row: Mapping[str, Any], saved_descriptions: Mapping[str, str]) -> str:
    uid = str(row.get("id") or "").strip()
    saved = saved_descriptions.get(uid) or ""
    if saved:
        return short_description(saved)
    existing = row.get("description")
    if isinstance(existing, str) and existing.strip():
        return short_description(existing)
    name = str(row.get("name") or "").strip()
    goal = str(row.get("goal") or "").strip()
    if name and (name.lower() != uid.lower() or not goal):
        return short_description(name)
    if goal:
        return short_description(goal)
    return short_description(name or uid)


def _can_stop(row: Mapping[str, Any], verb: str) -> bool:
    if verb not in {"Run", "Needs you"}:
        return False
    lifecycle = row.get("lifecycle")
    if isinstance(lifecycle, Mapping):
        turn = lifecycle.get("turn")
        return isinstance(turn, str) and bool(turn.strip())
    return True


def _parse_iso_seconds(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip()).timestamp()
    except ValueError:
        return None


def _read_subagent_telemetry(client: Any, subagent_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Read per-subagent model, tokens, tok/s, and TPM from `journal.sqlite` (read-only)."""
    state = getattr(client, "state", None)
    run = getattr(client, "run", None)
    wanted = [str(uid) for uid in subagent_ids if uid]
    if state is None or not run or not wanted:
        return {}
    db_path = Path(state) / "journal.sqlite"
    if not db_path.is_file():
        return {}
    conn = None
    try:
        conn = sqlite3.connect(f"file:{quote(str(db_path), safe='/:')}?mode=ro", uri=True, timeout=0.3)
        placeholders = ",".join("?" for _ in wanted)
        rows = conn.execute(
            f"""
            SELECT t.role, s.receipt, et_req.at, et_ans.at
            FROM turns t
            JOIN turn_steps s ON s.run = t.run AND s.turn = t.id
            LEFT JOIN event_time et_req ON et_req.run = t.run AND et_req.seq = s.requested_seq
            LEFT JOIN event_time et_ans ON et_ans.run = t.run AND et_ans.seq = s.answered_seq
            WHERE t.run = ? AND t.role IN ({placeholders}) AND s.receipt IS NOT NULL
            ORDER BY s.answered_seq ASC, s.step ASC
            """,
            (str(run), *wanted),
        ).fetchall()
        last_turn_times: dict[str, float] = {}
        try:
            turn_rows = conn.execute(
                f"""
                SELECT t.role, MAX(et.at)
                FROM turns t
                LEFT JOIN jobs j ON j.run = t.run AND j.id = t.id
                LEFT JOIN event_time et ON et.run = t.run AND et.seq = j.seq
                WHERE t.run = ? AND t.role IN ({placeholders})
                GROUP BY t.role
                """,
                (str(run), *wanted),
            ).fetchall()
            for role_name, raw_at in turn_rows:
                parsed_t = _parse_iso_seconds(raw_at)
                if role_name and parsed_t is not None:
                    last_turn_times[str(role_name)] = parsed_t
        except sqlite3.Error:
            pass
    except (sqlite3.Error, OSError):
        return {}
    finally:
        if conn is not None:
            conn.close()

    stats: dict[str, dict[str, Any]] = {}
    for role, raw_receipt, req_at, ans_at in rows:
        uid = str(role)
        try:
            receipt = json.loads(raw_receipt) if isinstance(raw_receipt, str) else {}
        except ValueError:
            receipt = {}
        if not isinstance(receipt, Mapping):
            receipt = {}
        usage = receipt.get("usage")
        usage_map = usage if isinstance(usage, Mapping) else {}
        counts = {key: usage_map.get(key) for key in ("input_tokens", "output_tokens", "total_tokens")}
        if "total_tokens" not in usage_map and all(
            type(n) is int and n >= 0 for n in (counts["input_tokens"], counts["output_tokens"])
        ):
            counts["total_tokens"] = counts["input_tokens"] + counts["output_tokens"]
        model = str(receipt.get("model") or "").strip()

        t0 = _parse_iso_seconds(req_at)
        t1 = _parse_iso_seconds(ans_at)
        dur = t1 - t0 if t0 is not None and t1 is not None and t1 >= t0 else None

        rec = stats.setdefault(uid, {
            "model": "",
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "steps": 0,
            "active_s": 0.0,
            "first_t": None,
            "last_t": None,
        })
        if model:
            rec["model"] = model
        for key, value in counts.items():
            if type(value) is int and value >= 0 and rec[key] is not None:
                rec[key] += value
            else:
                rec[key] = None
        rec["steps"] += 1
        rec["active_s"] = rec["active_s"] + dur if rec["active_s"] is not None and dur is not None else None
        if t0 is not None and (rec["first_t"] is None or t0 < rec["first_t"]):
            rec["first_t"] = t0
        if t1 is not None and (rec["last_t"] is None or t1 > rec["last_t"]):
            rec["last_t"] = t1

    out: dict[str, dict[str, Any]] = {}
    all_uids = set(stats) | set(last_turn_times)
    for uid in all_uids:
        rec = stats.get(uid)
        if rec is None:
            out[uid] = {
                "model": "",
                "input_tokens": None,
                "output_tokens": None,
                "total_tokens": None,
                "steps": 0,
                "tps": None,
                "tpm": None,
                "last_at": int(last_turn_times[uid]),
            }
            continue
        active_s = rec["active_s"]
        tps = tpm = None
        if active_s is not None:
            span_s = rec["last_t"] - rec["first_t"]
            eff_s = active_s if active_s >= 0.2 else span_s
            if eff_s >= 0.2 and rec["output_tokens"] is not None:
                tps = round(rec["output_tokens"] / eff_s, 1)
            wall_s = max(span_s, active_s)
            if wall_s > 0 and rec["total_tokens"] is not None:
                tpm = round(rec["total_tokens"] * 60 / wall_s)
        last_candidates = [t for t in (rec["last_t"], rec["first_t"], last_turn_times.get(uid)) if t is not None]
        last_at = int(max(last_candidates)) if last_candidates else None
        out[uid] = {
            "model": rec["model"],
            "input_tokens": rec["input_tokens"],
            "output_tokens": rec["output_tokens"],
            "total_tokens": rec["total_tokens"],
            "steps": rec["steps"],
            "tps": tps,
            "tpm": tpm,
            "last_at": last_at,
        }
    return out


def enrich_subagent_rows(client: Any, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach 7-word `description`, concise `verb`, `can_stop`, model, and token/TPM telemetry."""
    if not rows:
        return []
    sub_ids = [
        str(row.get("id") or "").strip()
        for row in rows
        if isinstance(row, Mapping) and row.get("group") == "subagents" and row.get("id")
    ]
    saved = _read_subagent_descriptions(client) if sub_ids else {}
    telemetry = _read_subagent_telemetry(client, sub_ids) if sub_ids else {}
    enriched: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping) or row.get("group") != "subagents":
            enriched.append(row)
            continue
        item = dict(row)
        uid = str(item.get("id") or "").strip()
        desc = _resolve_description(item, saved)
        verb = subagent_verb(item.get("status"))
        can_stop = _can_stop(item, verb)
        item["description"] = desc
        item["verb"] = verb
        item["can_stop"] = can_stop
        raw_progress = item.get("progress")
        progress = dict(raw_progress) if isinstance(raw_progress, Mapping) else {}
        if desc:
            progress.setdefault("description", desc)
        stats = telemetry.get(uid)
        settings = dict(item.get("settings")) if isinstance(item.get("settings"), Mapping) else {}
        model_name = (stats or {}).get("model") or ""
        if not model_name:
            raw_setting_model = str(settings.get("model") or "").strip()
            if raw_setting_model and raw_setting_model != "—":
                model_name = raw_setting_model
        if model_name:
            progress["model"] = model_name
            if not settings.get("model") or settings.get("model") == "—":
                settings["model"] = model_name
        if settings:
            item["settings"] = settings
        if stats:
            if stats["input_tokens"] is not None:
                progress["input_tokens"] = str(stats["input_tokens"])
            if stats["output_tokens"] is not None:
                progress["output_tokens"] = str(stats["output_tokens"])
            if stats["total_tokens"] is not None:
                progress["total_tokens"] = str(stats["total_tokens"])
            if stats["steps"] > 0:
                progress["steps"] = str(stats["steps"])
            if stats["tps"] is not None:
                progress["tps"] = f"{stats['tps']:.1f}".rstrip("0").rstrip(".")
            if stats["tpm"] is not None:
                progress["tpm"] = str(stats["tpm"])
            if stats.get("last_at"):
                progress["last_at"] = str(stats["last_at"])
        if progress:
            item["progress"] = progress
        enriched.append(item)
    return enriched


def _collect_subagents(
    client: Any,
    owner: Mapping[str, Any],
    active_agents: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Build enriched regular subagent rows from `active_agents` plus any live owner nodes."""
    activity_turns: dict[str, str] = {}
    for fact in owner.get("side_activity") or ():
        if not isinstance(fact, Mapping):
            continue
        role = fact.get("role")
        turn = fact.get("turn")
        phase = str(fact.get("phase") or "").strip().lower()
        if isinstance(role, str) and role and isinstance(turn, str) and turn and phase in _LIVE_PHASES:
            activity_turns[role] = turn

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for agent in active_agents:
        if not isinstance(agent, Mapping) or agent.get("group") != "subagents":
            continue
        uid = str(agent.get("id") or "").strip()
        if not uid:
            continue
        item = dict(agent)
        if uid in activity_turns:
            raw_lc = item.get("lifecycle")
            lc = dict(raw_lc) if isinstance(raw_lc, Mapping) else {}
            lc.setdefault("turn", activity_turns[uid])
            item["lifecycle"] = lc
        seen.add(uid)
        rows.append(item)

    for node in owner.get("nodes") or ():
        if not isinstance(node, Mapping) or node.get("class") != "subagent":
            continue
        uid = str(node.get("id") or "").strip()
        if not uid or uid in seen:
            continue
        state = str(node.get("state") or "closed").strip().lower()
        row: dict[str, Any] = {
            "id": uid,
            "name": str(node.get("display_name") or uid),
            "group": "subagents",
            "status": "Running" if state == "open" else state.replace("_", " ").capitalize(),
            "goal": str(node.get("goal") or ""),
            "lifecycle": {"turn": activity_turns[uid]} if uid in activity_turns else {},
        }
        seen.add(uid)
        rows.append(row)

    return enrich_subagent_rows(client, rows)


def _row_turn(row: Mapping[str, Any]) -> str | None:
    lifecycle = row.get("lifecycle")
    if isinstance(lifecycle, Mapping):
        turn = lifecycle.get("turn")
        if isinstance(turn, str) and turn.strip():
            return turn.strip()
    return None


def _summary_item(row: Mapping[str, Any]) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": str(row.get("id") or ""),
        "name": str(row.get("name") or row.get("id") or ""),
        "description": str(row.get("description") or ""),
        "status": str(row.get("status") or ""),
        "verb": str(row.get("verb") or "Run"),
        "can_stop": bool(row.get("can_stop")),
    }
    if (turn := _row_turn(row)) is not None:
        item["turn"] = turn
    return item


def _running_label_list(running: Sequence[Mapping[str, Any]]) -> str:
    if not running:
        return "none running"
    parts = [
        f"{row['id']} ({row['description']})" if row.get("description") and row["description"] != row["id"] else str(row["id"])
        for row in running[:6]
    ]
    extra = f" +{len(running) - 6} more" if len(running) > 6 else ""
    return ", ".join(parts) + extra


def _match_subagent(target: str, candidates: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    needle = target.strip().lower()
    if not needle:
        return None
    for field in ("id", "name", "description"):
        for row in candidates:
            if str(row.get(field) or "").strip().lower() == needle:
                return row
    prefix_matches = [
        row
        for row in candidates
        if str(row.get("id") or "").strip().lower().startswith(needle)
        or str(row.get("name") or "").strip().lower().startswith(needle)
    ]
    return prefix_matches[0] if len(prefix_matches) == 1 else None


def _stop_refusal(error: str, message: str, running: Sequence[Mapping[str, Any]], *, target: str | None = None) -> dict[str, Any]:
    running_items = [
        {"id": str(row["id"]), "name": str(row["name"]), "description": str(row["description"])}
        for row in running
    ]
    suffix = f" Running: {_running_label_list(running)}" if running else " No subagents running."
    payload: dict[str, Any] = {
        "ok": False,
        "refused": True,
        "error": error,
        "status": f"{message}.{suffix}",
        "running_subagents": running_items,
    }
    if target is not None:
        payload["target"] = target
    return payload


def handle_subagent_slash(
    client: Any,
    owner: Mapping[str, Any],
    rest: str,
    *,
    submit_core_fn: Callable[[str], Any],
    active_agents: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Handle `/subagent` and `/subagents` slash commands: list/toggle, stop, or delegate a goal."""
    raw = str(rest or "").strip()
    parts = raw.split(None, 1) if raw else []
    head = parts[0].lower() if parts else ""
    tail = parts[1].strip() if len(parts) > 1 else ""

    subagents = _collect_subagents(client, owner, active_agents)
    running = [row for row in subagents if row.get("can_stop") and _row_turn(row) is not None]

    if not raw or head in {"list", "status"}:
        if not subagents:
            status_text = "No subagents"
        else:
            noun = "subagent" if len(subagents) == 1 else "subagents"
            live_count = sum(1 for row in subagents if row.get("verb") in {"Run", "Needs you"})
            status_text = f"{len(subagents)} {noun} · {live_count} running"
        return {
            "ok": True,
            "status": status_text,
            "subagents": [_summary_item(row) for row in subagents],
            "action": "toggle_subagents",
        }

    if head in {"stop", "cancel"}:
        if not tail:
            return _stop_refusal("missing_subagent_target", "Specify a subagent id or name to stop", running)
        matched = _match_subagent(tail, running)
        if matched is None:
            existing = _match_subagent(tail, subagents)
            if existing is not None:
                return _stop_refusal(
                    "subagent_not_running",
                    f"Subagent '{existing['id']}' is not running ({existing['verb']})",
                    running,
                    target=tail,
                )
            return _stop_refusal("subagent_not_found", f"Unknown subagent '{tail}'", running, target=tail)
        turn = _row_turn(matched)
        if turn is None:
            return _stop_refusal(
                "subagent_not_running",
                f"Subagent '{matched['id']}' has no active turn",
                running,
                target=tail,
            )
        reply = client.send("cancel", id=turn)
        if not isinstance(reply, Mapping) or "outcome" not in reply or not stop_taken(reply):
            return _stop_refusal(
                "subagent_turn_changed",
                f"Could not stop subagent '{matched['id']}'",
                running,
                target=tail,
            )
        label = str(matched.get("description") or matched["id"])
        return {
            "ok": True,
            "status": f"Stopping {label}…",
            "stopped": {
                "id": str(matched["id"]),
                "name": str(matched["name"]),
                "description": str(matched.get("description") or ""),
                "turn": turn,
            },
        }

    if head == "run":
        goal = tail
        if not goal:
            return {
                "ok": False,
                "refused": True,
                "error": "missing_subagent_goal",
                "status": "Usage: /subagent <goal>",
            }
    else:
        goal = raw

    instruction = (
        "Delegate this focused task to a regular subagent using delegate_subagents "
        f"(include a 7-word max description): {goal}"
    )
    receipt = submit_core_fn(instruction)
    result: dict[str, Any] = {
        "ok": True,
        "status": "Delegating to subagent…",
        "description": short_description(goal),
        "goal": goal,
    }
    if isinstance(receipt, Mapping):
        result["receipt"] = dict(receipt)
    return result
