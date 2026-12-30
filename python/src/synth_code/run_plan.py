"""One reading of the journal's plan for the conversation, Mac bridge and /plan.

A checkmark means Core reports that task done. Never promote one to a verdict, an
approval, evidence of a live process or permission to send a follow-up.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple

KINDS = frozenset(("goal.changed", "plan.updated"))
_GLYPHS = {"pending": "○", "in_progress": "◉", "done": "✓", "blocked": "!", "failed": "×"}
_PRIORITY = ("failed", "blocked", "in_progress", "pending")
_LABEL = {"failed": "Failed", "blocked": "Blocked", "in_progress": "Current", "pending": "Next"}


def summary(plan: Mapping[str, Any]) -> str:
    """One line for a folded plan, including a reason to look at failed work."""
    if not plan.get("goal"):
        return "Goal cleared"
    steps = plan["steps"]
    if not steps:
        return f"Goal · {plan['goal']}"
    done = sum(step["status"] == "done" for step in steps)
    focus = next((step for state in _PRIORITY for step in steps if step["status"] == state), None)
    current = f"{_LABEL[focus['status']]} · {focus['title']}" if focus else plan["goal"]
    return f"Plan · {done}/{len(steps)} done · {current}"


def describe(plan: Mapping[str, Any] | None) -> str:
    if not plan:
        return "No current plan"
    lines = [f"{'Goal' if plan['pinned'] else 'Plan'} · {plan['goal']}"]
    steps = plan["steps"]
    if steps:
        done = sum(step["status"] == "done" for step in steps)
        lines[0] += f" · {done}/{len(steps)} done"
    for step in steps:
        status = step["status"]
        state = f" · {_LABEL[status]}" if status in ("blocked", "failed", "in_progress") else ""
        lines.append(f"{_GLYPHS[status]} {step['title']}{state}")
    return "\n".join(lines)


def command(client: Any, name: str, rest: str) -> dict[str, Any]:
    """Read first and bind a mutation to that revision, including clear."""
    if name not in ("goal", "plan") or name == "plan" and rest:
        raise ValueError("Usage: /plan")
    current = client.send("plan")
    if not rest or rest == "status":
        return current
    if rest in ("pause", "resume", "edit"):
        raise ValueError("Usage: /goal TEXT or /goal clear")
    goal = "" if rest == "clear" else rest.removeprefix("edit ").strip()
    return client.send("set_goal", expected_revision=current["revision"], goal=goal)


def _legacy(event: Mapping[str, Any]) -> dict[str, Any] | None:
    """An attached terminal's turn-local checklist is useful history. It never pins a goal."""
    data = event["payload"]
    if data.get("action") != "checklist" or not data.get("items"):
        return None
    return {"goal": "Checklist", "pinned": False, "steps": [
        {"title": item["text"], "status": "in_progress" if item["state"] == "active" else item["state"]}
        for item in data["items"]
    ]}


def item(event: Mapping[str, Any]) -> dict[str, Any] | None:
    """A plan row is independent of the expandable group of tool calls around it."""
    kind = event["kind"]
    if kind in KINDS:
        plan = event["payload"]
    elif kind == "agent.ui.changed" and event.get("actor") == "core":
        if (plan := _legacy(event)) is None:
            return None
    else:
        return None
    row = {"seq": event["seq"], "turn": event.get("turn"), "recipient": "core",
           "role": "activity", "text": summary(plan)}
    if plan.get("goal"):
        row["plan"] = {**plan, "revision": event["seq"], "legacy": kind not in KINDS}
    return row


def _saved_before_run(saved: dict[str, Any], pin: dict[str, Any], prompt: dict[str, Any]) -> bool:
    """A saved, empty goal may be pinned again by the adjacent research submission."""
    if prompt.get("recipient") != "core" or prompt.get("role") != "user" or prompt.get("queued"):
        return False
    for row in (saved, pin):
        plan = row.get("plan")
        if (row.get("turn") or row.get("recipient") != "core" or row.get("role") != "activity"
                or not plan or plan["legacy"] or not plan["pinned"] or plan["steps"]
                or plan["goal"] != prompt.get("text")):
            return False
    # A restart and its input are recorded in one transaction. Do not fold across gaps.
    return saved["seq"] + 1 == pin["seq"] and pin["seq"] + 1 == prompt["seq"]


def coalesce(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Update a checklist where it first appeared in the turn. Preserve older turns."""
    places: dict[tuple[str, bool], int] = {}
    rows: list[dict[str, Any]] = []
    for index, row in enumerate(items):
        plan, turn = row.get("plan"), row.get("turn")
        if (plan and not turn and 0 < index < len(items) - 1
                and _saved_before_run(items[index - 1], row, items[index + 1])):
            # Retain the launch revision. The native client joins it to the prompt.
            rows[-1] = row
            continue
        if plan and turn:
            key = (turn, plan["legacy"])
            if key in places:
                previous = rows[places[key]]
                rows[places[key]] = {**previous, "plan": plan, "text": row["text"]}
                continue
            places[key] = len(rows)
        rows.append(row)
    return rows


class DesktopPlan(NamedTuple):
    """Clearing a goal advances its revision too. Only a never-set goal has revision zero."""

    plan: dict[str, Any] | None
    revision: int


def desktop_current(local: Any, epoch: str, cursor: int, after: int, events: list[dict[str, Any]]) -> DesktopPlan:
    """Read the latest plan once on a late attach. Subsequent frames use the event stream.

    A cache entry covers through its cursor in one run and epoch only. A new connection
    may attach beyond the transcript window, or after a gap that included a clear.
    """
    key = (local.client.run, epoch)
    newest = next((event for event in reversed(events) if event["kind"] in KINDS), None)
    cached = getattr(local, "desktop_run_plan", None)
    if newest is not None:
        payload = newest["payload"]
        plan = {**payload, "revision": newest["seq"]} if payload["goal"] else None
        current = DesktopPlan(plan, newest["seq"])
    elif cached and cached[0] == key and after <= cached[1] <= cursor:
        current = cached[2]
    elif after > 0:
        snapshot = local.client.send("plan")
        if snapshot["revision"] > cursor:
            raise ValueError("desktop_history_changed")
        plan = dict(snapshot["plan"], revision=snapshot["revision"]) if snapshot["plan"] else None
        current = DesktopPlan(plan, snapshot["revision"])
    else:
        current = DesktopPlan(None, 0)
    local.desktop_run_plan = key, cursor, current
    return current
