"""Deliver native local candidate completions to one armed promotion review."""

from __future__ import annotations

import fcntl
import json
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from .history import events
from .promotion_local import (
    SCHEMA,
    SHA256,
    SOURCE,
    LocalPromotionRefused,
    _completion,
    _digest,
    _encoded,
    _native_fact,
    _require_workspace,
)
from .promotion_review import (
    PROMOTION_EVENT_KIND,
    PROMOTION_WORKFLOW_SLUG,
    PromotionRefusalCode,
    PromotionReviewError,
    PromotionReviewExecutor,
    RunnerCapabilities,
    SeedEvaluation,
)
from .research_events import research_event
from .workflow_runtime import (
    AdmissionStatus,
    CommittedEvent,
    WorkflowLedger,
    WorkspacePolicy,
    resolve_workspace_policy,
)

__all__ = [
    "arm_next_candidate",
    "deliver_candidate",
    "promotion_guard",
    "promotion_status",
    "routing_key",
]

ARM = "synth.promotion.next-candidate.v1"


@contextmanager
def promotion_guard(ledger: WorkflowLedger):
    ledger.root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (ledger.root / ".promotion.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def routing_key(ledger: WorkflowLedger) -> str:
    return _digest(str(ledger.root.resolve()).encode())


def _subscription(
    client: Any, ledger: WorkflowLedger
) -> tuple[dict | None, dict | None]:
    route = routing_key(ledger)
    arm = selected = None
    for row in events(client):
        fact = research_event(row)
        if fact["kind"] not in {"core.decision", "experiment.observation"}:
            continue
        summary = fact["payload"].get("summary")
        if not isinstance(summary, str) or not summary.startswith("{"):
            continue
        try:
            data = json.loads(summary)
        except json.JSONDecodeError:
            # Other users of research notes can begin a free-text note with '{'.
            continue
        if not isinstance(data, dict) or data.get("ledger") != route:
            continue
        if fact["kind"] == "core.decision" and data.get("schema") == ARM:
            arm, selected = (
                {**data, "seq": fact["seq"], "sha256": _digest(summary.encode())},
                None,
            )
        if (
            arm is not None
            and selected is None
            and fact["kind"] == "experiment.observation"
            and data.get("schema") == SCHEMA
        ):
            selected = fact
    return arm, selected


def _policy_document(policy: WorkspacePolicy) -> dict:
    return {
        "workspace_id": policy.workspace_id,
        "granted_roles": {
            role: sorted(caps) for role, caps in policy.granted_roles.items()
        },
        "max_runs_per_workflow": policy.max_runs_per_workflow,
        "max_effects_per_run": policy.max_effects_per_run,
        "allowed_sources": sorted(policy.allowed_sources),
        "approved_probe_digests": sorted(policy.approved_probe_digests),
        "allow_experimental_ar_swarm": policy.allow_experimental_ar_swarm,
    }


def _admitted_run(client: Any, ledger: WorkflowLedger, arm: dict, selected: dict):
    return next(
        (
            row
            for row in ledger.list_runs(workspace_id=arm["policy"]["workspace_id"])
            if row.source_run_id == client.run
            and row.event_source == SOURCE
            and row.event_seq == selected["seq"]
            and row.revision == arm["revision"]
        ),
        None,
    )


def _arm_status(
    client: Any, ledger: WorkflowLedger, arm: dict, selected: dict | None
) -> dict:
    state = "armed"
    if selected is not None:
        state = "delivery_pending"
        admitted = _admitted_run(client, ledger, arm, selected)
        if admitted is not None:
            if admitted.status in (
                AdmissionStatus.FIRED,
                AdmissionStatus.UNCONFIRMED_DELIVERY,
            ):
                try:
                    PromotionReviewExecutor(ledger).inspect_review(
                        admitted.workflow_run_id
                    )
                except PromotionReviewError as error:
                    if error.code is not PromotionRefusalCode.RECEIPT_NOT_FOUND:
                        raise
                else:
                    state = "reviewed"
            else:
                state = "review_refused"
    if (
        state in {"armed", "delivery_pending"}
        and ledger.active_revision() != arm["revision"]
    ):
        state = "stale_arm"
    return {
        "state": state,
        "native_arm_seq": arm["seq"],
        "arm_sha256": arm["sha256"],
        "revision": arm["revision"],
        "selected_event_seq": None if selected is None else selected["seq"],
    }


def promotion_status(client: Any, ledger: WorkflowLedger) -> dict:
    """Inspect the arm and its selected event without admitting either."""
    arm, selected = _subscription(client, ledger)
    return (
        {"state": "unarmed"}
        if arm is None
        else _arm_status(client, ledger, arm, selected)
    )


def arm_next_candidate(
    client: Any,
    workspace: Path,
    ledger: WorkflowLedger,
    policy: WorkspacePolicy,
    *,
    cause: int,
    replace_seq: int | None = None,
    replace_sha256: str | None = None,
) -> dict:
    """Persist the owner's one-shot choice before any eligible completion."""
    _require_workspace(client, workspace)
    definition = ledger.active_definition()
    if (
        definition.workflow_id != PROMOTION_WORKFLOW_SLUG
        or definition.origin.get("workspace_id") != policy.workspace_id
        or policy.allowed_sources
        and SOURCE not in policy.allowed_sources
    ):
        raise LocalPromotionRefused("local_promotion_requires_saved_workspace_review")
    resolve_workspace_policy(definition, policy)
    data = {
        "schema": ARM,
        "ledger": routing_key(ledger),
        "revision": definition.revision(),
        "policy": _policy_document(policy),
    }
    prior, selected = _subscription(client, ledger)
    status = None if prior is None else _arm_status(client, ledger, prior, selected)
    outstanding = status is not None and status["state"] in {
        "armed",
        "delivery_pending",
        "stale_arm",
    }
    same = prior is not None and all(prior[key] == value for key, value in data.items())
    replaces = None
    if replace_seq is not None or replace_sha256 is not None:
        if (
            type(replace_seq) is not int
            or replace_seq < 1
            or replace_sha256 is None
            or not SHA256.fullmatch(replace_sha256)
        ):
            raise LocalPromotionRefused("local_promotion_replacement_identity_required")
        replaces = {"seq": replace_seq, "sha256": replace_sha256}
        if same and prior.get("replaces") == replaces:
            return status
        if (
            not outstanding
            or replaces["seq"] != prior["seq"]
            or replaces["sha256"] != prior["sha256"]
        ):
            raise LocalPromotionRefused("local_promotion_replacement_identity_mismatch")
        data["replaces"] = replaces
    elif outstanding:
        if same:
            return status
        raise LocalPromotionRefused("local_promotion_next_already_armed")
    seq, _ = _native_fact(
        client,
        f"promotion-arm-{uuid.uuid4()}",
        "core.decision",
        cause if replaces is None else replaces["seq"],
        data,
    )
    return _arm_status(
        client, ledger, {**data, "seq": seq, "sha256": _digest(_encoded(data))}, None
    )


def deliver_candidate(client: Any, ledger: WorkflowLedger) -> dict:
    """Converge on the first committed completion after the last owner arm."""
    arm, selected = _subscription(client, ledger)
    if selected is None:
        return {
            "state": "unarmed" if arm is None else "armed",
            "receipt": None,
            "experiments_launched": 0,
        }

    from .review_workflow import _parse_policy

    assert arm is not None
    data = json.loads(selected["payload"]["summary"])
    body = _completion(ledger, data)
    policy = _parse_policy(arm["policy"])
    if (
        ledger.active_revision() != arm["revision"]
        and _admitted_run(client, ledger, arm, selected) is None
    ):
        raise LocalPromotionRefused("local_promotion_armed_revision_changed")
    event = CommittedEvent(
        workspace_id=policy.workspace_id,
        run_id=client.run,
        seq=selected["seq"],
        kind=PROMOTION_EVENT_KIND,
        source=SOURCE,
        payload=data,
        timestamp_seconds=int(datetime.fromisoformat(selected["at"]).timestamp()),
    )
    review = PromotionReviewExecutor(ledger).run_on_next_candidate(
        event=event,
        baseline=[SeedEvaluation.from_payload(row) for row in body["baseline"]],
        candidate=[SeedEvaluation.from_payload(row) for row in body["candidate"]],
        policy=policy,
        revision=arm["revision"],
        runner_capabilities=RunnerCapabilities(supports_local_confirmation=False),
    )
    return {
        "state": (
            "delivery_pending"
            if review["admission"]["status"] == "paused"
            else "reviewed"
            if review["receipt"] is not None
            else "review_refused"
        ),
        "native_arm_seq": arm["seq"],
        "delivered_event_seq": selected["seq"],
        **review,
    }
