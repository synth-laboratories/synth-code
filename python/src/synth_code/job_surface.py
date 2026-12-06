"""Use the registered source contract to project job metrics and lifecycle."""

from __future__ import annotations

from collections.abc import Mapping

from .harbor_runtime_projection import runtime_progress
from .job_tray import TERMINAL, JobRow

__all__ = ["JOB_PACKS", "project_job", "source_job_notice"]

JOB_PACKS = frozenset({"jobs", "glyph", "harbor", "hillclimb", "containers"})
_ALIASES = {
    "completed": "succeeded", "finished": "succeeded", "cancelled": "stopped",
    "cancel_requested": "stop_requested",
}


def project_job(plugin: str, fact: Mapping, frame: Mapping) -> JobRow:
    return JobRow.project(_state(plugin, fact), _state(plugin, frame))


def _state(plugin: str, data: Mapping) -> dict:
    if not data:
        return {}
    state = dict(data)
    if (status := data.get("status")) in _ALIASES:
        state["status"] = _ALIASES[status]
    if plugin == "hillclimb":
        campaign = data.get("campaign", {})
        state.update(
            job=data.get("run", ""),
            operation="Hillclimb",
            task=data.get("target"),
            best=data.get("score"),
            result=data.get("heldout", campaign.get("heldout")),
            budget_usd=campaign.get("cap_usd"),
        )
        if "total" not in data:
            state["step"] = data.get("completed")
        if "ci_low" in data and "ci_high" in data:
            state["confidence_interval"] = (data["ci_low"], data["ci_high"])
    if plugin == "harbor":
        state["job"] = data.get("harbor_job_id") or data.get("job", "")
        state["operation"] = data.get("job", "Harbor")
        state["tail"] = "\n".join(data.get("logs", ()))
        if "counts" in data:
            state.update(runtime_progress(data["counts"]))
    if plugin in {"glyph", "containers"}:
        state.update(
            job=data.get("run", ""),
            operation="Containers" if plugin == "containers" else data.get("spec", {}).get("name", "Glyph"),
            completed=data.get("ended"),
            total=data.get("planned"),
            status="running" if status == "working" else state.get("status", "?"),
        )
        if plugin == "containers":
            state["glyph_run_id"] = state["job"]
    return state


def source_job_notice(event) -> JobRow | None:
    data = event["payload"]
    plugin = data.get("plugin")
    versions = (1, 2, 3) if plugin == "hillclimb" else (1, 2)
    if (
        not isinstance(plugin, str)
        or plugin not in JOB_PACKS
        or event.get("actor_ref") != {"kind": "plugin", "id": plugin}
        or data.get("dialect") != f"{plugin}-state"
        or data.get("dialect_version") not in versions
        or data.get("kind") != "state"
    ):
        return None
    row = project_job(plugin, data["payload"], {})
    if row.identity and (
        row.state in TERMINAL or row.state in {"paused", "quota_paused"}
    ):
        return row
    return None
