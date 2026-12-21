"""Owned local background job projection and fail-closed Stop control for Desktop."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from ..job_tray import TERMINAL, job_title
from ..research_job_launch_custody import record_stop_refused
from ..research_jobs import IDENTIFIER, STOP_ALREADY_FINISHED, Job, Runner

__all__ = ["desktop_local_jobs", "stop_desktop_local_job"]

_HEX_JOB_ID = re.compile(r"[0-9a-f]{64}")
_SCAN_LIMIT = 128
_VISIBLE_LIMIT = 16


def desktop_local_jobs(client, workspace: str | Path) -> list[dict[str, object]]:
    """Return active owned local background jobs scoped to `(client.state, client.run, workspace)`."""
    root = Path(client.state).resolve() / "research-jobs"
    if not root.is_dir():
        return []
    resolved_workspace = Path(workspace).resolve()
    now_ns = time.time_ns()
    rows: list[dict[str, object]] = []
    scanned = 0
    for directory in sorted(root.iterdir()):
        if scanned >= _SCAN_LIMIT:
            break
        scanned += 1
        if not directory.is_dir() or directory.is_symlink():
            continue
        req_path = directory / "request.json"
        if not req_path.is_file():
            continue
        try:
            raw = json.loads(req_path.read_bytes())
        except (OSError, ValueError):
            continue
        if (
            not isinstance(raw, dict)
            or raw.get("run") != client.run
            or raw.get("runner") != Runner.LOCAL.value
            or not isinstance(raw.get("workspace"), str)
            or not isinstance(raw.get("operation"), str)
            or IDENTIFIER.fullmatch(raw["operation"]) is None
        ):
            continue
        if Path(raw["workspace"]).resolve() != resolved_workspace:
            continue
        operation = raw["operation"]
        job = Job(client.state, client.run, resolved_workspace, operation)
        if directory.resolve() != job.directory:
            continue
        try:
            status = job.status()
        except (OSError, ValueError, KeyError, TypeError):
            continue
        state = status.get("state")
        if not isinstance(state, str) or state in TERMINAL or state == "idle":
            continue
        row: dict[str, object] = {
            "id": job.identity,
            "operation": operation,
            "title": job_title(operation, job.identity),
            "state": state,
            "can_stop": client.viewer is None and state not in TERMINAL,
        }
        started = status.get("started")
        if isinstance(started, dict) and type(started.get("started_at_ns")) is int:
            elapsed_ms = max(0, (now_ns - started["started_at_ns"]) // 1_000_000)
            row["elapsed_ms"] = elapsed_ms
        rows.append(row)
    rows.sort(key=lambda item: (str(item["operation"]), str(item["id"])))
    return rows[:_VISIBLE_LIMIT]


def stop_desktop_local_job(
    client,
    workspace: str | Path,
    job_id: object,
    operation: object,
) -> dict[str, object]:
    """Stop one active owned local background job; refuse read-only, mismatched, or settled targets."""
    if (
        not isinstance(job_id, str)
        or _HEX_JOB_ID.fullmatch(job_id) is None
        or not isinstance(operation, str)
        or IDENTIFIER.fullmatch(operation) is None
    ):
        raise ValueError("invalid_job_stop")
    if client.viewer is not None:
        raise ValueError("job_stop_read_only")
    job = Job(client.state, client.run, Path(workspace).resolve(), operation)
    if job.identity != job_id:
        raise ValueError("job_identity_mismatch")
    try:
        result = job.stop(require_active=True)
    except ValueError as error:
        if str(error) == STOP_ALREADY_FINISHED:
            record_stop_refused(client, job, operation)
            return {
                "status": "Already finished",
                "refused": "already_finished",
                "job": job_id,
            }
        raise
    return {"status": "", "state": result["state"], "job": job_id}
