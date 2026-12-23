"""Pure projection of host-validated Harbor runtime observations."""

from __future__ import annotations


def runtime_progress(counts: dict) -> dict:
    """Map disjoint broker counters to the retained Harbor progress vocabulary."""
    return {
        "completed": counts["completed"] + counts["errored"] + counts["cancelled"],
        "total": counts["total"],
        "errored": counts["errored"],
    }


def project_runtime_board(job: dict, rollouts: dict) -> dict:
    """Project already validated same-job observations for a scoped feed."""
    if job["job"] != rollouts["job"]:
        raise ValueError("Harbor runtime observation belongs to a different job")
    rows = rollouts["rollouts"]
    return {
        "job": job["job"],
        "harbor_job_id": job["job"],
        "status": job["state"],
        "counts": rollouts["counts"],
        **runtime_progress(rollouts["counts"]),
        "judged": sum("reward" in row for row in rows),
        "trials": [
            {"id": row["trial"], "status": row["state"], "reward": row.get("reward")}
            for row in rows
        ],
    }
