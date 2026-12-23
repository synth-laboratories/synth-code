"""Join Temper worker checkpoint cancellations to independently promoted results."""

from __future__ import annotations

import json
import math
from pathlib import Path

from synth_code.limits import LIMITS

__all__ = ["checkpoint_outcomes"]

_MAX_EVENTS_BYTES = 32 * LIMITS.hillclimb_glyph_record_bytes_max
_CANCELLED = "hillclimb:worker_checkpoint_cancelled"


def checkpoint_outcomes(
    extensions: list[dict], records: dict, receipt: dict, events_path: Path | None
) -> dict:
    cancellations = [
        event["body"]
        for event in sorted(extensions, key=lambda row: row["seq"])
        if event["kind"] == _CANCELLED and event["delivery"] == "authoritative"
    ]
    if not cancellations:
        return {}
    selected = cancellations[-LIMITS.glyph_ar_board_items_max :]
    outcome = {
        "checkpoint_cancellations": [
            {
                key: row[key]
                for key in (
                    "worker_id",
                    "evaluation_id",
                    "attempt",
                    "policy_sha256",
                    "operation_id",
                    "verification_phase",
                    "source_event_seq",
                )
            }
            for row in selected
        ]
    }
    if events_path is not None:
        outcome["checkpoint_promotions"] = _join_promotions(
            events_path, receipt, cancellations, records
        )
    return outcome


def _join_promotions(
    path: Path, receipt: dict, cancellations: list[dict], records: dict
) -> list[dict]:
    with path.open("rb") as stream:
        payload = stream.read(_MAX_EVENTS_BYTES + 1)
    if not payload.endswith(b"\n") or len(payload) > _MAX_EVENTS_BYTES:
        raise ValueError("Temper run events are incomplete or exceed their byte limit")
    events = [json.loads(line) for line in payload.splitlines()]
    run = receipt["run_id"]
    if any(
        event["run_id"] != run or event["seq"] != index
        for index, event in enumerate(events, 1)
    ):
        raise ValueError(
            "Temper run events do not form a contiguous journal for the receipt"
        )
    terminal = [event for event in events if event["kind"] == "completed"]
    if len(terminal) != 1 or (
        terminal[0]["status"],
        terminal[0]["reason"],
        terminal[0]["policy_id"],
    ) != (receipt["status"], receipt["stop_reason"], receipt["champion_policy_id"]):
        raise ValueError("Temper run terminal event does not match its receipt")
    for row in cancellations:
        sequence = row["source_event_seq"]
        if type(sequence) is not int or not 1 <= sequence < terminal[0]["seq"]:
            raise ValueError(
                "Checkpoint cancellation source event is outside the run journal"
            )
        source = events[sequence - 1]
        if source["kind"] != "worker_checkpoint_cancelled" or any(
            source[key] != row[key]
            for key in (
                "worker_id",
                "evaluation_id",
                "attempt",
                "policy_sha256",
                "operation_id",
                "verification_phase",
            )
        ):
            raise ValueError(
                "Checkpoint cancellation does not match the original Temper operation"
            )
    return _promoted_evaluations(events, cancellations, records, terminal[0]["seq"])


def _promoted_evaluations(
    events: list[dict], cancellations: list[dict], records: dict, terminal_sequence: int
) -> list[dict]:
    committed_policies = {
        row["body"]["policy_id"]
        for row in records.values()
        if row["kind"] == "policy_version"
    }
    cancelled_evaluations = {row["evaluation_id"] for row in cancellations}
    sources = {
        (row["slot_tag"], row["policy_id"]): row
        for row in events
        if row["kind"] == "champion_promoted"
    }
    sealed_evaluations: dict[str, list[dict]] = {}
    for row in events:
        if row["kind"] == "evaluation_progress" and (
            row.get("split") == "sealed" and row.get("phase") == "sealed_verification"
        ):
            sealed_evaluations.setdefault(row["evaluation_id"], []).append(row)
    results = []
    for row in events:
        if row["kind"] != "candidate_handoff" or row.get("state") != "accepted":
            continue
        worker, digest = row["slot_tag"], row["policy_sha256"]
        evaluation = f"eval-{worker}-{digest[:16]}-sealed"
        progress = sealed_evaluations.get(evaluation)
        if progress is None:
            continue  # Public handoffs are not sealed results.
        promotion = sources.get((worker, digest[:16]))
        score = row["sealed_score"]
        if (
            promotion is None
            or not promotion["seq"] < row["seq"] < terminal_sequence
            or promotion["policy_id"] not in committed_policies
            or not any(
                witness["slot_tag"] == worker and witness["seq"] < promotion["seq"]
                for witness in progress
            )
            or evaluation in cancelled_evaluations
            or type(score) not in (int, float)
            or not math.isfinite(score)
            or score != promotion["val_score"]
        ):
            raise ValueError(
                "Promoted checkpoint cannot be joined to an independent sealed evaluation"
            )
        results.append(
            {
                "worker_id": worker,
                "evaluation_id": evaluation,
                "attempt": row["attempt"],
                "policy_sha256": digest,
                "score": score,
                "source_event_seq": promotion["seq"],
            }
        )
    return results[-LIMITS.glyph_ar_board_items_max :]
