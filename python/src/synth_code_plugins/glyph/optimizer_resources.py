"""Project resource observations from a bound optimizer Glyph receipt."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from synth_code.resource_dispute import ProjectScope, ScopedMeter, WorkloadKind

from .resource_views import (
    RESOURCE_SNAPSHOT_SCHEMA,
    ResourceReplayState,
    ResourceViewSnapshot,
)

__all__ = ["project_optimizer_resources"]

_WORKLOADS = {
    "gepa": (WorkloadKind.GEPA, "hillclimb"),
    "gepa-ai": (WorkloadKind.UPSTREAM_GEPA_AI, "hillclimb"),
    "ar-single": (WorkloadKind.AR_SINGLE, "ar_single"),
    "ar-swarm": (WorkloadKind.AR_SWARM, "ar_swarm"),
}


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _reset(value: Any) -> str | None:
    if not isinstance(value, str) or not value.endswith("Z"):
        return None
    try:
        return datetime.fromisoformat(value).isoformat().replace("+00:00", "Z")
    except ValueError:
        return None


def project_optimizer_resources(
    board: Mapping[str, Any], receipt: Mapping[str, str]
) -> ResourceViewSnapshot | None:
    """The run owner is the source boundary; callback and quota data are observational.

    Execution or evaluator completion alone cannot settle a provider ledger. Native
    approval and dispute decisions remain absent until their own authority is supplied.
    """
    workload, key = _WORKLOADS[receipt["workload"]]
    if key not in board:
        return None
    progress = board[key]
    run = board["run"]
    # Legacy Glyph producers expose stable run and producer IDs, without a workspace
    # account or project ID. Keep these views isolated to that recorded source.
    scope = ProjectScope(workspace_id=f"glyph/{receipt['producer_id']}", project_id=run)
    lifecycle = progress.get("lifecycle")
    state = {
        "queued": ResourceReplayState.QUEUED,
        "quota_paused": ResourceReplayState.OVER_BUDGET,
    }.get(lifecycle, ResourceReplayState.OBSERVING)
    provider = "Provider capability unavailable"
    limit = "Decisive limit unavailable"
    allocation = None
    reset = None
    cap = None
    confirmed = None
    meters: tuple[ScopedMeter, ...] = ()
    if workload is WorkloadKind.UPSTREAM_GEPA_AI:
        provider = "Upstream callbacks · observations"
        if isinstance(budget := progress.get("eval_budget"), Mapping):
            used, total = _count(budget.get("used")), _count(budget.get("total"))
            if total is not None:
                limit = f"Evaluator cap {total}"
                if used is not None:
                    limit = f"Evaluator calls {used}/{total}"
                meters = (
                    ScopedMeter(
                        "evaluation-calls",
                        "Evaluator calls",
                        scope,
                        "steps",
                        "receipt",
                        measured_value=used,
                        cap_value=total,
                        receipt_id=receipt["event_id"],
                    ),
                )
    elif workload is WorkloadKind.GEPA:
        confirmed = _count(progress.get("spend_micros"))
        if isinstance(window := progress.get("subscription_window"), Mapping):
            provider = "Subscription usage observed"
            used = window.get("used_percent")
            reset = _reset(window.get("reset_at"))
            if type(used) in (int, float) and 0 <= used <= 100:
                limit = f"Subscription used {used:g}%"
                meters = (
                    ScopedMeter(
                        "subscription-window",
                        "Subscription window",
                        scope,
                        "quota_pct",
                        "receipt",
                        measured_value=used,
                        reset_at_utc=reset,
                        receipt_id=receipt["event_id"],
                    ),
                )
        if (active := _count(progress.get("in_flight"))) is not None:
            allocation = f"{active} in-flight rollouts"
    elif workload is WorkloadKind.AR_SWARM and isinstance(
        spend := progress.get("spend"), Mapping
    ):
        confirmed = (
            _count(spend.get("receipt_micros"))
            if spend.get("state") == "measured"
            else None
        )
        cap = _count(spend.get("budget_micros"))
        if cap is not None:
            limit = "Recorded USD cap"

    return ResourceViewSnapshot(
        schema=RESOURCE_SNAPSHOT_SCHEMA,
        scope=scope,
        run_id=run,
        job_id=run,
        workload=workload,
        provider_capability=provider,
        replay_state=state,
        seq=progress["cursor"],
        decisive_limit=limit,
        available_action="Inspect receipt",
        active_allocation=allocation,
        reset_at_utc=reset,
        confirmed_usd_micros=confirmed,
        cap_usd_micros=cap,
        spend_unavailable_reason=None
        if confirmed is not None
        else "No confirmed spend receipt",
        receipt_id=receipt["event_id"],
        receipt_source=receipt["source"],
        meters=meters,
        observed_only=workload is WorkloadKind.UPSTREAM_GEPA_AI,
    )
