"""Read measurements from Harbor JobResult documents (SYN-6271)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from uuid import UUID

from .limits import LIMITS

__all__ = ["progress"]

RESULT_BYTES_MAX = LIMITS.research_job_result_bytes_max


def progress(path: Path) -> dict:
    try:
        with path.open("rb") as source:
            raw = source.read(RESULT_BYTES_MAX + 1)
    except FileNotFoundError:
        return {"state": "awaiting_harbor_result"}
    if len(raw) > RESULT_BYTES_MAX:
        return {"state": "harbor_result_exceeds_observation_limit"}
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        # Harbor overwrites its result file in place while the job is active.
        return {"state": "harbor_result_unreadable"}
    if not isinstance(value, dict) or value.get("schema_version", 1) != 1:
        return {"state": "harbor_result_schema_unsupported"}
    try:
        identity = str(UUID(value["id"]))
        total = value["n_total_trials"]
        completed = value["stats"]["n_completed_trials"]
        errored = value["stats"]["n_errored_trials"]
    except (KeyError, TypeError, AttributeError, ValueError):
        return {"state": "harbor_result_schema_unsupported"}
    if (
        type(total) is not int
        or type(completed) is not int
        or type(errored) is not int
        or not 0 < total <= 2**63 - 1
        or completed < 0
        or errored < 0
        or max(completed, errored) > total
    ):
        return {"state": "harbor_result_measurements_invalid"}
    return {
        "state": "measured",
        "harbor_job_id": identity,
        "completed_trials": completed,
        "errored_trials": errored,
        "total_trials": total,
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
