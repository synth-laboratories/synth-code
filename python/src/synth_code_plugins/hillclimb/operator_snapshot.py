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
    if not isinstance(document, dict) or document.get("schema_version") != f"hillclimb.cli.{kind}.v1":
        raise ValueError(f"Unsupported Hillclimb {kind} schema")
    return document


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
    projects = {}
    meters = []
    activity = []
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
    for item in feed["reports"]:
        if item["run_id"] != run or item["project_id"] not in projects:
            raise ValueError("Hillclimb feed and dashboard recording identities differ")
        actions = dict.fromkeys(
            row["action_taken"]
            for row in (*item["replies"], *item.get("reply_actions", ()))
            if row["action_taken"] is not None
        )
        reports.append({
            "id": item["report_id"],
            "project": projects[item["project_id"]]["name"],
            "summary": item["summary"][:256],
            "status": "decision pending" if item["decision_pending"] else "reported",
            "reply_action": " · ".join(actions)[:128],
        })
    return {
        "run": run,
        "status": "recorded",
        "project": [
            {"name": item["name"], "status": item["status"]}
            for item in projects.values()
        ][:_ROWS_MAX],
        "report": reports[:_ROWS_MAX],
        "meter": meters[:_ROWS_MAX],
        "provider": activity[:_ROWS_MAX],
    }
