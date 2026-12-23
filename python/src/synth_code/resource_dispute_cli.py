"""Record owner decisions about an exact resource observation in the attached run."""

from __future__ import annotations

import fcntl
import os
import stat
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from .resource_dispute import (
    DisputeErrorCode,
    DisputeResolution,
    DisputeState,
    DisputeStore,
    DisputeTargetKind,
    ResourceDispute,
    ResourceDisputeError,
)
from .resource_snapshot import ResourceViewSnapshot

__all__ = ["attach_disputes", "dispute_revision", "parser", "run"]

_VIEW_ID = "glyph-resources"


def parser(command) -> None:
    command.add_argument("--source", required=True)
    actions = command.add_subparsers(dest="dispute_action", required=True)
    actions.add_parser("list")
    open_action = actions.add_parser("open-charge")
    open_action.add_argument("--receipt", required=True)
    open_action.add_argument("--reason", required=True)
    for action in ("review", "uphold", "withdraw"):
        one = actions.add_parser(action)
        one.add_argument("dispute")
        one.add_argument("--revision", required=True)
        one.add_argument("--reason", required=True)


def _store(state: Path, run: str) -> DisputeStore:
    key = sha256(run.encode("utf-8")).hexdigest()
    return DisputeStore(state / "resource-disputes" / f"{key}.ndjson")


def _save(
    store: DisputeStore, dispute: ResourceDispute, expected: str | None = None
) -> None:
    lock = store.path.with_suffix(".lock")
    lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(
        lock,
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ResourceDisputeError(
                DisputeErrorCode.UNSAFE_PATH, "Invalid dispute lock"
            )
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ResourceDisputeError(
                DisputeErrorCode.STALE_VERSION, "Another dispute write is active"
            ) from exc
        store.save(dispute, expected_head_sha256=expected)
    finally:
        os.close(descriptor)


def _scoped_disputes(state: Path, run: str, snapshot: ResourceViewSnapshot):
    return tuple(
        dispute
        for dispute in _store(state, run).list_disputes(scope=snapshot.scope)
        if dispute.run_id == snapshot.run_id and dispute.job_id == snapshot.job_id
    )


def dispute_revision(state: Path, run: str) -> int | None:
    try:
        return _store(state, run).path.stat(follow_symlinks=False).st_mtime_ns
    except FileNotFoundError:
        return None


def attach_disputes(state: Path, run: str, payload: dict) -> dict:
    """Attach local owner records to the matching receipt scope only."""
    raw = payload.get("resource_view")
    if not isinstance(raw, dict):
        return payload
    snapshot = ResourceViewSnapshot.from_dict(raw)
    disputes = _scoped_disputes(state, run, snapshot)
    if disputes:
        return payload | {
            "resource_disputes": [dispute.to_dict() for dispute in disputes]
        }
    return payload


def run(client, args):
    if getattr(client, "viewer", None) is not None:
        raise ResourceDisputeError(DisputeErrorCode.SCOPE_MISMATCH, "Owner scope is required")
    source = args["source"]
    state = client.send("source.snapshot", source=source, view_id=_VIEW_ID)
    registration = state["registration"]
    fact = state.get("facts", {}).get("state", {}).get("fact", {})
    raw = fact.get("payload", {}).get("resource_view")
    if (
        registration.get("plugin") != "glyph"
        or registration.get("source") != source
        or not isinstance(raw, dict)
    ):
        raise ResourceDisputeError(
            DisputeErrorCode.DISPUTE_NOT_FOUND,
            "The source has no qualified optimizer resource receipt",
        )
    snapshot = ResourceViewSnapshot.from_dict(raw)
    store = _store(client.state, client.run)
    action = args["dispute_action"]
    if action == "list":
        return [
            item.to_dict() | {"head_sha256": item.head_sha256}
            for item in _scoped_disputes(client.state, client.run, snapshot)
        ]

    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    event_id = str(uuid4())
    if action == "open-charge":
        receipt = args["receipt"]
        if snapshot.receipt_id != receipt or snapshot.confirmed_usd_micros is None:
            raise ResourceDisputeError(
                DisputeErrorCode.STALE_VERSION,
                "Expected the current confirmed charge receipt",
            )
        dispute_id = (
            "charge-" + sha256(f"{source}\0{receipt}".encode()).hexdigest()[:32]
        )
        dispute = ResourceDispute.open(
            dispute_id=dispute_id,
            event_id=event_id,
            scope=snapshot.scope,
            run_id=snapshot.run_id,
            job_id=snapshot.job_id,
            workload=snapshot.workload,
            target_kind=DisputeTargetKind.CHARGE_ATTRIBUTION,
            original_decision_id=receipt,
            affected_revision_sha256=snapshot.digest_sha256(),
            reason=args["reason"],
            evidence_refs=(f"glyph:{receipt}",),
            actor_id="owner",
            occurred_at_utc=now,
            disputed_usd_micros=snapshot.confirmed_usd_micros,
        )
        _save(store, dispute)
    else:
        original = store.get(args["dispute"], scope=snapshot.scope)
        expected = args["revision"]
        if original.head_sha256 != expected:
            raise ResourceDisputeError(
                DisputeErrorCode.STALE_VERSION, "Refresh the dispute revision"
            )
        if action == "review":
            dispute = original.begin_review(
                event_id=event_id,
                actor_id="owner",
                occurred_at_utc=now,
                note=args["reason"],
            )
        elif action == "withdraw":
            dispute = original.withdraw(
                event_id=event_id,
                actor_id="owner",
                occurred_at_utc=now,
                reason=args["reason"],
            )
        else:
            resolution = DisputeResolution(
                resolution_id=str(uuid4()),
                decided_at_utc=now,
                owner_id="owner",
                target_state=DisputeState.RESOLVED_UPHELD,
                summary=args["reason"],
                original_decision_id=original.original_decision_id,
            )
            dispute = original.resolve(
                event_id=event_id, resolution=resolution, occurred_at_utc=now
            )
        _save(store, dispute, expected)
    return dispute.to_dict() | {"head_sha256": dispute.head_sha256}
