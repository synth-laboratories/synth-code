"""Follow Harbor jobs through the owning run's trusted plugin dispatcher."""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Mapping
from hashlib import sha256

from synth_code_plugins._sdk.backend_process import BackendRefused
from synth_code_plugins._sdk.contracts import Health

from . import plugin_commands
from .client import bound_workspace
from .harbor_runtime_projection import project_runtime_board
from .limits import LIMITS

JOB_REFERENCE = "harbor-job:"
_JOB = re.compile(r"[a-f0-9]{32}")
_TERMINAL = frozenset({"succeeded", "failed", "cancelled"})
_SETTLED_BOARD_STATUSES = frozenset(
    {"completed", "succeeded", "failed", "interrupted", "cancelled", "stopped"}
)
_NON_TERMINAL_STATUSES = frozenset({"running", "pending", "queued", "unknown"})
_GRADED_DISPOSITIONS = frozenset({"measured", "multi_score"})
_FLOAT_FORMAT = ".15g"
_REPLY_FIELDS = {
    "reattach": {"job", "state", "counts"},
    "follow": {"job", "rollouts", "counts"},
}
_SNAPSHOT_ATTEMPTS = LIMITS.harbor_source_snapshot_attempts


def _normalize_wire_floats(value):
    """Canonicalize finite binary floats so JSON/SQLite round-trips remain stable."""
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("Harbor payload contains a non-finite float")
        rounded = float(format(value, _FLOAT_FORMAT))
        return 0.0 if rounded == 0.0 else rounded
    if type(value) is dict:
        return {key: _normalize_wire_floats(item) for key, item in value.items()}
    if type(value) is list:
        return [_normalize_wire_floats(item) for item in value]
    return value


def canonicalize_payload(value):
    """Return a deterministic JSON-comparable form resilient to binary float round-trip drift."""
    normalized = _normalize_wire_floats(value)
    if type(normalized) is float and normalized.is_integer():
        return int(normalized)
    if type(normalized) is dict:
        return {key: canonicalize_payload(item) for key, item in sorted(normalized.items())}
    if type(normalized) is list:
        return [canonicalize_payload(item) for item in normalized]
    return normalized


def _canonical_json(value) -> str:
    return json.dumps(
        canonicalize_payload(value),
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _trial_ids(board: Mapping) -> set[str]:
    ids: set[str] = set()
    for row in board.get("trials") or ():
        if isinstance(row, Mapping) and isinstance(row.get("id"), str):
            ids.add(row["id"])
    for entry in board.get("evidence") or ():
        if isinstance(entry, Mapping) and isinstance(entry.get("attempt_id"), str):
            ids.add(entry["attempt_id"])
    return ids


def _has_explicit_override(retained: Mapping, candidate: Mapping, latest_id: str | None) -> bool:
    old_rev = retained.get("revision")
    new_rev = candidate.get("revision")
    if type(new_rev) is int:
        if type(old_rev) is int and new_rev > old_rev:
            return True
        if old_rev is None and new_rev > 0:
            return True
    correction = candidate.get("correction_of")
    if isinstance(correction, str) and correction:
        valid_targets = {target for target in (latest_id, retained.get("harbor_job_id")) if isinstance(target, str)}
        return correction in valid_targets
    return False


def _evidence_regression(old_entry: Mapping, new_entry: Mapping) -> str | None:
    old_sealed = old_entry.get("sealed") if isinstance(old_entry.get("sealed"), Mapping) else {}
    new_sealed = new_entry.get("sealed") if isinstance(new_entry.get("sealed"), Mapping) else {}
    if old_sealed.get("grade_disposition") in _GRADED_DISPOSITIONS:
        new_disp = new_sealed.get("grade_disposition")
        if new_disp not in _GRADED_DISPOSITIONS and not new_sealed.get("grade_error"):
            return "sealed_grade_regressed"
    old_cost = old_entry.get("cost") if isinstance(old_entry.get("cost"), Mapping) else {}
    new_cost = new_entry.get("cost") if isinstance(new_entry.get("cost"), Mapping) else {}
    old_reported = old_cost.get("reported_usd") if isinstance(old_cost.get("reported_usd"), Mapping) else {}
    new_reported = new_cost.get("reported_usd") if isinstance(new_cost.get("reported_usd"), Mapping) else {}
    if old_reported.get("kind") == "measured" and new_reported.get("kind") != "measured":
        return "billing_regressed_to_unavailable"
    old_est = old_cost.get("estimated_usd") if isinstance(old_cost.get("estimated_usd"), Mapping) else {}
    new_est = new_cost.get("estimated_usd") if isinstance(new_cost.get("estimated_usd"), Mapping) else {}
    if (
        old_est.get("kind") == "estimated"
        and new_reported.get("kind") != "measured"
        and new_est.get("kind") != "estimated"
    ):
        return "estimated_billing_regressed"
    old_timing = old_entry.get("timing") if isinstance(old_entry.get("timing"), Mapping) else {}
    new_timing = new_entry.get("timing") if isinstance(new_entry.get("timing"), Mapping) else {}
    old_total = old_timing.get("total_s") if isinstance(old_timing.get("total_s"), Mapping) else {}
    new_total = new_timing.get("total_s") if isinstance(new_timing.get("total_s"), Mapping) else {}
    if old_total.get("kind") == "measured" and new_total.get("kind") != "measured":
        return "timing_regressed_to_unavailable"
    return None


def detect_harbor_rollback(
    retained: object,
    candidate: Mapping,
    *,
    latest_id: str | None = None,
) -> str | None:
    """Return a refusal cause if candidate silently rolls back a retained Harbor settlement."""
    if not isinstance(retained, Mapping) or "status" not in retained:
        return None
    if retained.get("status") == "in_doubt" or candidate.get("status") == "in_doubt":
        return None
    old_job = retained.get("harbor_job_id")
    new_job = candidate.get("harbor_job_id")
    if isinstance(old_job, str) and isinstance(new_job, str) and old_job != new_job:
        return None
    if _has_explicit_override(retained, candidate, latest_id):
        return None
    has_new_attempt = bool(_trial_ids(candidate) - _trial_ids(retained))
    old_status = retained.get("status")
    new_status = candidate.get("status")
    if old_status in _SETTLED_BOARD_STATUSES and new_status in _NON_TERMINAL_STATUSES and not has_new_attempt:
        return "execution_status_regressed"
    old_completed = retained.get("completed")
    new_completed = candidate.get("completed")
    if type(old_completed) is int and type(new_completed) is int and new_completed < old_completed and not has_new_attempt:
        return "completed_count_regressed"
    new_evidence = {
        entry["attempt_id"]: entry
        for entry in (candidate.get("evidence") or ())
        if isinstance(entry, Mapping) and isinstance(entry.get("attempt_id"), str)
    }
    new_trials = {
        row["id"]: row
        for row in (candidate.get("trials") or ())
        if isinstance(row, Mapping) and isinstance(row.get("id"), str)
    }
    for old_row in retained.get("trials") or ():
        if not isinstance(old_row, Mapping):
            continue
        tid = old_row.get("id")
        new_row = new_trials.get(tid)
        if not isinstance(new_row, Mapping):
            continue
        if old_row.get("status") in _SETTLED_BOARD_STATUSES and new_row.get("status") in _NON_TERMINAL_STATUSES:
            return "trial_status_regressed"
        if old_row.get("reward") is not None and new_row.get("reward") is None:
            ev = new_evidence.get(tid) or {}
            sealed = ev.get("sealed") if isinstance(ev.get("sealed"), Mapping) else {}
            outcome = ev.get("outcome") if isinstance(ev.get("outcome"), Mapping) else {}
            if not sealed.get("grade_error") and not outcome.get("exception_type"):
                return "grade_regressed_to_unavailable"
    for old_entry in retained.get("evidence") or ():
        if not isinstance(old_entry, Mapping):
            continue
        new_entry = new_evidence.get(old_entry.get("attempt_id"))
        if not isinstance(new_entry, Mapping):
            continue
        reason = _evidence_regression(old_entry, new_entry)
        if reason is not None:
            return reason
    return None


def _preserved_rollback_frame(source, latest_payload: Mapping, reason: str) -> dict:
    preserved = dict(latest_payload)
    if getattr(getattr(source, "spec", None), "dialect_version", 2) != 1:
        preserved["source_health"] = Health.IN_DOUBT.value
        preserved["conflict"] = {
            "code": "harbor_snapshot_rollback",
            "cause": reason,
        }
    return preserved


def _emit_in_doubt_refusal(source, job_id: str, error: BackendRefused, clock) -> None:
    v1_only = getattr(getattr(source, "spec", None), "dialect_version", 2) == 1
    frame: dict = {"job": job_id, "harbor_job_id": job_id, "status": "in_doubt", "trials": []}
    if not v1_only:
        frame["evidence"] = []
        frame["refusal"] = {"code": error.code, "stage": error.stage, "cause": error.cause}
    try:
        publish_state(source, frame, None, None, health=Health.UNAVAILABLE, observed_health=Health.IN_DOUBT, clock=clock)
    except Exception as pub_error:
        source.health(Health.IN_DOUBT)
        raise error from pub_error


def _refresh_health(source, health: Health, observed_health: Health, heard_at: float | None, now: float) -> tuple[float, Health]:
    if (
        health is not observed_health
        or heard_at is None
        or now - heard_at >= LIMITS.source_heartbeat_seconds
    ):
        # Emit health before update because public Sample.update() unwinds via SampleReady.
        source.health(observed_health)
        return now, observed_health
    return heard_at, health


def publish_state(
    source,
    payload: dict,
    previous: dict | None,
    heard_at: float | None,
    *,
    health: Health = Health.UNAVAILABLE,
    observed_health: Health = Health.CONNECTED,
    clock=time.monotonic,
) -> tuple[dict, float, Health]:
    """Retain a changed Harbor observation, fence numeric drift and rollbacks, and refresh health."""
    payload = _normalize_wire_floats(payload)
    canonical_new = _canonical_json(payload)
    changed = previous is None or canonical_new != _canonical_json(previous)
    fact_seq: int | None = None
    if changed:
        retained = source.gateway.send("source.snapshot", source=source.identity)
        state_head = retained.get("facts", {}).get("state", {})
        if type(state_head.get("seq")) is int:
            fact_seq = state_head["seq"]
        latest = state_head.get("fact", {})
        latest_payload = latest.get("payload")
        rollback_reason = detect_harbor_rollback(latest_payload, payload, latest_id=latest.get("id"))
        if rollback_reason is not None:
            preserved = _preserved_rollback_frame(source, latest_payload, rollback_reason)
            now = clock()
            heard_at, health = _refresh_health(source, health, Health.IN_DOUBT, heard_at, now)
            if previous is None or _canonical_json(preserved) != _canonical_json(previous):
                source.update(preserved)
                previous = preserved
            return previous, heard_at, health
        if latest_payload is None or _canonical_json(latest_payload) != canonical_new:
            encoded = json.dumps(
                [latest.get("id"), canonicalize_payload(payload)],
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
            receipt = source.fact(
                f"{source.job_key}-{sha256(encoded).hexdigest()[:32]}", payload
            )
            if isinstance(receipt, Mapping) and type(receipt.get("seq")) is int:
                fact_seq = receipt["seq"]
    now = clock()
    heard_at, health = _refresh_health(source, health, observed_health, heard_at, now)
    if changed:
        live_payload = payload
        if fact_seq is not None and getattr(getattr(source, "spec", None), "dialect_version", 2) != 1:
            live_payload = payload | {"observed_fact_seq": fact_seq}
        source.update(live_payload)
        previous = payload
    return previous, heard_at, health


def _validate_max_polls(max_polls: int | None) -> None:
    if max_polls is not None and (type(max_polls) is not int or max_polls < 1):
        raise ValueError("max_polls must be a positive integer")


def pin_trial_board(
    payload: dict, pinned_trial: str | None, *, explicit: bool = False
) -> tuple[dict, str | None]:
    """Keep a bound Harbor trial fixed across revisions, refusing silent swaps."""
    trials = payload.get("trials")
    if not isinstance(trials, list):
        trials = []
    evidence = payload.get("evidence")
    if pinned_trial is None:
        return payload, (trials[0]["id"] if len(trials) == 1 else None)
    matched: str | None = None
    for row in trials:
        if isinstance(row, dict) and row.get("id") == pinned_trial:
            matched = pinned_trial
            break
    if matched is None and isinstance(evidence, list):
        for entry in evidence:
            if not isinstance(entry, dict):
                continue
            identity = entry.get("identity") or {}
            candidates = {entry.get("attempt_id"), identity.get("trial_name"), identity.get("id")}
            if pinned_trial in candidates and isinstance(entry.get("attempt_id"), str):
                matched = entry["attempt_id"]
                break
    if matched is None:
        raise BackendRefused("harbor_trial_identity_changed", "source", "bound_trial_missing")
    if not explicit:
        return payload, matched
    scoped = dict(payload)
    scoped["trials"] = [row for row in trials if isinstance(row, dict) and row.get("id") == matched]
    if isinstance(evidence, list):
        scoped["evidence"] = [
            entry for entry in evidence if isinstance(entry, dict) and entry.get("attempt_id") == matched
        ]
    return scoped, matched


def live_feed(
    client,
    endpoint: str,
    *,
    dispatch=None,
    clock=None,
    sleep=None,
    stop_event=None,
    max_polls: int | None = None,
    trial_id: str | None = None,
):
    """Prepare a trusted publisher callback after confirming job ownership."""
    _validate_max_polls(max_polls)
    call_plugin = plugin_commands.run if dispatch is None else dispatch
    now = time.monotonic if clock is None else clock
    wait = time.sleep if sleep is None else sleep
    job = endpoint.removeprefix(JOB_REFERENCE)
    if not _JOB.fullmatch(job):
        raise BackendRefused(
            "harbor_job_reference_invalid", "source", "expected_32_lowercase_hex"
        )
    if client.viewer is not None:
        raise BackendRefused("plugin_not_allowed", "source", "owner_required")
    try:
        workspace = bound_workspace(client)
    except (KeyError, TypeError) as error:
        raise BackendRefused(
            "harbor_source_unbound", "source", "original_workspace_required"
        ) from error
    if not workspace.is_absolute():
        raise BackendRefused(
            "harbor_source_unbound", "source", "original_workspace_required"
        )

    arguments = json.dumps({"job": job})

    def read(verb):
        reply = call_plugin(
            client,
            workspace,
            plugin_action="call",
            pack="harbor",
            verb=verb,
            arguments=arguments,
        )
        if (
            not isinstance(reply, dict)
            or reply.keys() != _REPLY_FIELDS[verb]
            or reply["job"] != job
            or not isinstance(reply["counts"], dict)
        ):
            raise BackendRefused(
                "runtime_reply_invalid", "source", "unbound_harbor_job_receipt"
            )
        return reply

    def snapshot():
        # Separate service reads can straddle a transition. Only publish a
        # coherent observation, and never wait indefinitely for agreement.
        for _ in range(_SNAPSHOT_ATTEMPTS):
            state = read("reattach")
            rollouts = read("follow")
            counts = state["counts"]
            if counts == rollouts["counts"] and (
                state["state"] not in _TERMINAL
                or (counts.get("running") == 0 and counts.get("pending") == 0)
            ):
                return project_runtime_board(state, rollouts)
        raise BackendRefused(
            "harbor_source_counts_mismatch", "source", "inconsistent_runtime_snapshot"
        )

    initial = snapshot()

    def follow(source, _endpoint):
        if stop_event is not None and stop_event.is_set():
            return
        source.bind_job(job, {"harbor_job_id": job})
        payload, previous = initial, None
        pinned_trial = trial_id
        explicit_trial = trial_id is not None
        heard_at: float | None = None
        health = Health.UNAVAILABLE
        polls = 0
        while True:
            try:
                scoped, pinned_trial = pin_trial_board(
                    payload, pinned_trial, explicit=explicit_trial
                )
            except BackendRefused as error:
                _emit_in_doubt_refusal(source, job, error, now)
                raise
            previous, heard_at, health = publish_state(
                source, scoped, previous, heard_at, health=health, clock=now
            )
            polls += 1
            if (max_polls is not None and polls >= max_polls) or (
                stop_event is not None and stop_event.is_set()
            ):
                return
            wait(1)
            if stop_event is not None and stop_event.is_set():
                return
            payload = snapshot()

    return follow
