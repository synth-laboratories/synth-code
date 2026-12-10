"""Read the public Hillclimb operator CLI projections from one retained recording."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from uuid import UUID

__all__ = ["read_snapshot"]

_DASHBOARD = "operator-dashboard.json"
_FEED = "operator-feed.json"
_DOCUMENT_BYTES_MAX = 256 * 1024
_ROWS_MAX = 16


def _read(path: Path, kind: str) -> dict:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"Hillclimb {kind} must be a regular file")
        content = stream.read(_DOCUMENT_BYTES_MAX + 1)
    if len(content) > _DOCUMENT_BYTES_MAX:
        raise ValueError(f"Hillclimb {kind} exceeds its document budget")
    document = json.loads(content)
    if (
        not isinstance(document, dict)
        or document.get("schema_version") != f"hillclimb.cli.{kind}.v1"
    ):
        raise ValueError(f"Unsupported Hillclimb {kind} schema")
    return document


def _limit_decision(project: dict, meters: list[dict]) -> dict | None:
    breach = project.get("last_breach")
    if breach is None:
        return None
    if not isinstance(breach, dict):
        raise TypeError("Invalid Hillclimb limit decision")
    event = breach.get("event_id")
    action = breach.get("action")
    scope = breach.get("scope")
    observed = breach.get("observed")
    if (
        not isinstance(event, str)
        or str(UUID(event)) != event
        or action not in ("pause", "stop")
        or not isinstance(scope, str)
        or not 0 < len(scope) <= 32
        or (
            observed is not None
            and (
                type(observed) not in (float, int)
                or not 0 <= observed < float("inf")
            )
        )
    ):
        raise ValueError("Invalid Hillclimb limit decision")
    revision = {
        "event_id": event,
        "project_id": project["project_id"],
        "project": project["name"],
        "scope": scope,
        "action": action,
        "observed": observed,
    }
    matches = [meter for meter in meters if meter.get("budget_event_id") == event]
    if scope == "project" and len(matches) == 1:
        meter = matches[0]
        revision.update(
            meter=meter["meter"],
            unit=meter["unit"],
            budget=meter["limit"],
            source=meter["source"],
        )
        if meter["reset_at"] is not None:
            revision["reset_at"] = meter["reset_at"]
    return revision


def read_snapshot(path: Path) -> dict | None:
    """Import paired dashboard/feed output from the same immutable Glyph recording."""
    dashboard_path, feed_path = path / _DASHBOARD, path / _FEED
    if not path.is_dir() or not (dashboard_path.exists() or feed_path.exists()):
        return None
    dashboard = _read(dashboard_path, "dashboard")
    feed = _read(feed_path, "feed")
    run = dashboard["run_id"]
    if not isinstance(run, str) or str(UUID(run)) != run:
        raise ValueError("Hillclimb operator snapshot requires a recording run ID")
    watermark = dashboard.get("watermark")
    if watermark is not None and (type(watermark) is not int or watermark < 0):
        raise ValueError("Invalid Hillclimb operator watermark")
    projects = {}
    meters = []
    activity = []
    limit_decisions = {}
    for item in dashboard["projects"]:
        identity = item["project_id"]
        if identity in projects:
            raise ValueError("Duplicate project in Hillclimb operator dashboard")
        projects[identity] = item
        if last := item["last_activity"]:
            activity.append({
                "id": last["provider"],
                "role": last["role"],
                "project": item["name"],
            })
        if decision := _limit_decision(item, item["meters"]):
            event = decision["event_id"]
            if event in limit_decisions:
                raise ValueError(
                    "Duplicate limit decision in Hillclimb operator dashboard"
                )
            limit_decisions[event] = decision
        for meter in item["meters"]:
            row = {
                "id": meter["meter"],
                "project": item["name"],
                "unit": meter["unit"],
                "source": meter["source"],
                "value": meter["value"],
                "budget": meter["limit"],
            }
            for key in ("period", "reset_at"):
                if meter[key] is not None:
                    row[key] = meter[key]
            forecast = meter["forecast"]
            if forecast["source"] != "estimate":
                raise ValueError("Unsupported Hillclimb forecast source")
            if forecast["exhausted_at"] is not None:
                if not isinstance(forecast["exhausted_at"], str):
                    raise ValueError("Hillclimb depletion forecast must be a timestamp")
                row["forecast_text"] = f"Estimate · {forecast['exhausted_at']}"
            elif forecast["reason"] is not None:
                row["forecast_text"] = forecast["reason"]
            meters.append(row)
    reports = []
    linked_reports = {}
    for item in feed["reports"]:
        if item["run_id"] != run or item["project_id"] not in projects:
            raise ValueError("Hillclimb feed and dashboard recording identities differ")
        replies = (*item["replies"], *item.get("reply_actions", ()))
        actions = dict.fromkeys(
            row["action_taken"] for row in replies if row["action_taken"] is not None
        )
        report = {
            "id": item["report_id"],
            "project": projects[item["project_id"]]["name"],
            "summary": item["summary"][:256],
            "status": "decision pending" if item["decision_pending"] else "reported",
            "reply_action": " · ".join(actions)[:128],
        }
        evidence = item.get("evidence")
        references = {event for event in evidence if isinstance(event, str)} if isinstance(evidence, list) else set()
        relevant = [
            limit_decisions[event]
            for event in references
            if event in limit_decisions
            and limit_decisions[event]["project_id"] == item["project_id"]
        ]
        if len(relevant) == 1:
            event = item["event_id"]
            if not isinstance(event, str) or str(UUID(event)) != event:
                raise ValueError("Hillclimb limit review requires a report receipt")
            report.update(limit_event_id=relevant[0]["event_id"], event_id=event)
            reply_events = list(dict.fromkeys(
                row["event_id"]
                for row in replies
                if row["action_taken"] is not None and isinstance(row.get("event_id"), str)
            ))
            if any(str(UUID(reply)) != reply for reply in reply_events):
                raise ValueError("Hillclimb limit review requires canonical reply receipts")
            if reply_events:
                report["reply_event_ids"] = reply_events[-4:]
            if event in linked_reports:
                if linked_reports[event] != report:
                    raise ValueError("Conflicting Hillclimb limit review receipt")
                continue
            linked_reports[event] = report
        reports.append(report)
    return {
        "run": run,
        "status": "recorded",
        **({"watermark": watermark} if watermark is not None else {}),
        "project": [
            {"name": item["name"], "status": item["status"]}
            for item in projects.values()
        ][:_ROWS_MAX],
        "report": reports[:_ROWS_MAX],
        "meter": meters[:_ROWS_MAX],
        "provider": activity[:_ROWS_MAX],
        "limit_decision": list(limit_decisions.values())[:_ROWS_MAX],
    }
