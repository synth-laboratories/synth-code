"""Use the registered source contract to project job metrics and lifecycle."""

from __future__ import annotations

from collections.abc import Mapping
from math import isfinite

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


def _measured(quantity: object) -> int | float | None:
    if not isinstance(quantity, Mapping) or quantity.get("kind") != "measured":
        return None
    value = quantity.get("value")
    return value if type(value) in (int, float) and abs(value) <= 1e308 and isfinite(value) else None


def _harbor_metrics(data: Mapping) -> dict:
    # A trial receipt can describe the job only when there is exactly one trial.
    metrics = {"result": None, "cost_usd": None, "elapsed_seconds": None}
    evidence = data.get("evidence")
    if data.get("status") == "in_doubt" or data.get("refusal"):
        return metrics
    total = data.get("total")
    if type(total) is not int or total != 1:
        return metrics
    if not isinstance(evidence, list) or len(evidence) != 1 or not isinstance(evidence[0], Mapping):
        return metrics
    trial = evidence[0]
    outcome = trial.get("outcome")
    if isinstance(outcome, Mapping) and outcome.get("reward_valid") is True:
        metrics["result"] = _measured(outcome.get("reward"))
    cost = trial.get("cost")
    if isinstance(cost, Mapping):
        metrics["cost_usd"] = _measured(cost.get("reported_usd"))
    timing = trial.get("timing")
    if isinstance(timing, Mapping):
        duration = _measured(timing.get("total_s"))
        if duration is not None and 0 <= duration < 2**63:
            metrics["elapsed_seconds"] = int(duration)
    return metrics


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
        state.update(_harbor_metrics(state))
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
        # A running swarm's own board names the pack and the controls its process accepts.
        swarm = data.get("ar_swarm")
        if isinstance(swarm, Mapping) and (controls := swarm.get("controls")) is not None:
            state.update(control_pack=controls["pack"], control_verbs=tuple(controls["verbs"]))
        if isinstance(swarm, Mapping) and swarm.get("lifecycle") == "stale":
            state["status"] = "stale"  # the process is gone; the record still says running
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
