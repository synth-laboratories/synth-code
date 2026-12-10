"""Publish Hillclimb Temper evidence while preserving producer identities."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import time
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, UUID, uuid5

from synth_glyph import Writer
from synth_glyph.cli import project

from .limits import LIMITS
from .temper_checkpoint_outcome import checkpoint_outcomes

__all__ = ["follow", "publish"]

_WORKLOAD = {"autoresearch": "ar-single", "autoresearch-swarms": "ar-swarm"}
_TERMINAL = {"completed", "failed", "cancelled", "in_doubt", "stopped"}
_MAX_RECORD_BYTES = LIMITS.hillclimb_glyph_record_bytes_max
_MAX_JOURNAL_BYTES = 32 * _MAX_RECORD_BYTES
_ITEMS_MAX = LIMITS.glyph_ar_board_items_max
_FOLLOW_BINDING = "temper-follow.json"
_FOLLOW_INTERVAL_SECONDS = LIMITS.temper_glyph_follow_interval_seconds
_FOLLOW_TIMEOUT_SECONDS = LIMITS.hillclimb_glyph_observer_timeout_max_seconds


def _object(path: Path) -> dict:
    with path.open("rb") as stream:
        data = stream.read(_MAX_RECORD_BYTES + 1)
    if len(data) > _MAX_RECORD_BYTES:
        raise ValueError(f"Temper record exceeds byte limit: {path.name}")
    row = json.loads(data)
    if not isinstance(row, dict):
        raise TypeError(f"Temper record is not an object: {path.name}")
    return row


def _score(value: object) -> float | None:
    if type(value) not in (int, float) or not math.isfinite(value):
        return None
    return float(value)


def _experiments(projection: dict) -> tuple[list[dict], list[dict]]:
    records = projection["records"]
    judgments = {
        record["body"]["attempt"]: record["body"]["value"]
        for record in records.values()
        if record["kind"] == "judgment"
    }
    critic = {
        (event["body"]["step"], event["body"]["slot_tag"]): event["body"]
        for event in sorted(projection["extensions"], key=lambda event: event["seq"])
        if event["kind"] == "hillclimb:critic_verdict"
        and event["delivery"] == "authoritative"
        and "step" in event["body"]
        and "slot_tag" in event["body"]
    }
    attempts = []
    for attempt_id, attempt in records.items():
        if attempt["kind"] != "attempt":
            continue
        request = records[attempt["body"]["request"]]["body"]
        step, worker = request["step"], request["slot_tag"]
        value = judgments.get(attempt_id, {})
        score = _score(value.get("value")) if value.get("kind") == "measured" else None
        review = critic.get((step, worker), {})
        disposition = (
            review.get("verdict")
            or attempt["termination"]
            or attempt["execution"]
            or "unavailable"
        )
        attempts.append((step, worker, attempt_id, disposition, score, review))
    experiments = []
    workers = []
    for step, worker, attempt_id, disposition, score, review in sorted(attempts)[
        -_ITEMS_MAX:
    ]:
        reason = review.get("reason")
        experiment = {
            "id": attempt_id,
            "disposition": disposition,
            "score": score,
            "evaluation": f"Step {step}",
            "evidence_refs": [attempt_id],
        }
        if score is not None:
            experiment["evaluator_results"] = [
                {"metric": "reward", "value": score, "split": "validation"}
            ]
        if isinstance(reason, str):
            experiment["critic_feedback"] = reason[: LIMITS.gepa_ai_glyph_reason_chars]
        experiments.append(experiment)
        if step == 0:
            continue
        lane = {
            "id": attempt_id,
            "role": "worker",
            "status": disposition,
            "lane": worker,
            "best_score": score,
            "history": [
                {"experiment": attempt_id, "disposition": disposition, "score": score}
            ],
        }
        if review.get("verdict"):
            lane["critic_verdict"] = {
                "verdict": review["verdict"],
                "reason": experiment.get("critic_feedback"),
            }
        workers.append(lane)
    return experiments, workers


def _snapshot(
    receipt: dict, projection: dict, preregistration: dict, cursor: int,
    *, events_path: Path | None = None
) -> dict:
    experiments, workers = _experiments(projection)
    status = receipt["status"]
    score = _score(receipt.get("best_score"))
    policy = receipt.get("champion_policy_id")
    incumbent = (
        {"id": policy, "score": score, "split": "validation"} if policy else None
    )
    spend = receipt.get("spent_usd_micros") or {}
    measured = (
        spend.get("state") == "measured"
        and type(spend.get("value")) is int
        and spend["value"] >= 0
    )
    spend_state = (
        spend.get("state")
        if spend.get("state") in {"unknown", "in_doubt"}
        else "unavailable"
    )
    cap = preregistration.get("limits", {}).get("cost_usd_max")
    seed_heldout = _score(receipt.get("seed_heldout_score"))
    champion_heldout = _score(receipt.get("heldout_score"))
    held_out = None
    if seed_heldout is not None and champion_heldout is not None:
        held_out = {
            "mean_delta": champion_heldout - seed_heldout,
            "pairs": None,
            "ci_low": None,
            "ci_high": None,
        }
    common = {"cursor": cursor, "lifecycle": status, "held_out": held_out}
    if receipt["algorithm"] == "autoresearch":
        return common | {
            "stage": receipt.get("stop_reason") or receipt.get("stage"),
            "hypothesis": None,
            "incumbent": incumbent,
            "next_decision": None,
            "experiments": experiments,
            "meters": [
                {
                    "unit": "USD",
                    "source": "receipt" if measured else spend_state,
                    "value": spend["value"] / 1_000_000 if measured else None,
                    "budget": cap,
                }
            ],
        }
    return common | checkpoint_outcomes(
        projection["extensions"], projection["records"], receipt, events_path
    ) | {
        "shared_incumbent": incumbent,
        "workers": workers,
        "frontier": [
            {
                "id": policy,
                "score": score if policy == receipt.get("champion_policy_id") else None,
            }
            for policy in receipt.get("pareto_frontier", [])[-_ITEMS_MAX:]
        ],
        "spend": {
            "state": "measured" if measured else spend_state,
            "receipt_micros": spend["value"] if measured else None,
            "budget_micros": int(Decimal(str(cap)) * 1_000_000)
            if cap is not None
            else None,
        },
    }


def _registration(events: list[dict], preregistration: dict) -> dict:
    registrations = [
        event["body"]
        for event in events
        if event["kind"] == "hillclimb:preregistration"
        and event["delivery"] == "authoritative"
    ]
    if registrations != [preregistration | {"schema_version": 1}]:
        raise ValueError("Temper preregistration does not match its Glyph record")
    return registrations[0]


def publish(run_directory: Path, endpoint: Path) -> dict:
    """Create a Glyph source from one settled receipt and its original Temper stream."""
    receipt = _object(run_directory / "receipt.json")
    workload = _WORKLOAD.get(receipt.get("algorithm"))
    if receipt.get("schema_version") != "synth.run.receipt.v2" or workload is None:
        raise ValueError("Expected a Hillclimb AR run receipt")
    if receipt.get("status") not in _TERMINAL:
        raise ValueError("Expected a terminal Hillclimb AR run receipt")
    run_id = UUID(receipt["run_id"])
    resolved_plan = _object(run_directory / "resolved_plan.json")
    if (
        resolved_plan.get("plan_digest_sha256") != receipt["plan_digest_sha256"]
        or resolved_plan.get("algorithm") != receipt["algorithm"]
    ):
        raise ValueError("Temper resolved plan does not match the receipt")
    preregistration = _object(run_directory / "preregistration.json")
    if preregistration.pop("run_id", None) != str(run_id):
        raise ValueError("Temper preregistration does not match the receipt run")
    source = run_directory / "glyph_temper.ndjson"
    with source.open("rb") as stream:
        data = stream.read(_MAX_JOURNAL_BYTES + 1)
    if not data.endswith(b"\n") or len(data) > _MAX_JOURNAL_BYTES:
        raise ValueError("Temper Glyph stream is incomplete or exceeds its byte limit")
    lines = data.splitlines(keepends=True)
    events = [json.loads(line) for line in lines]
    if {row["run_id"] for row in events} != {str(run_id)}:
        raise ValueError("Temper Glyph stream run does not match the receipt")
    if len({row["producer_id"] for row in events}) != 1:
        raise ValueError("Expected one Temper journal producer")
    (producer,) = {event["producer_id"] for event in events}
    epochs: dict[str, list[bytes]] = {}
    for event, line in zip(events, lines, strict=True):
        epochs.setdefault(str(UUID(event["epoch"])), []).append(line)
    if endpoint.exists():
        raise FileExistsError(endpoint)
    with TemporaryDirectory(
        prefix=f".{endpoint.name}-", dir=endpoint.parent
    ) as directory:
        stage = Path(directory) / "glyph"
        producer_directory = stage / "producers" / str(UUID(producer))
        producer_directory.mkdir(parents=True)
        for epoch, recorded in epochs.items():
            (producer_directory / f"{epoch}.ndjson").write_bytes(b"".join(recorded))
        projection = project(stage)
        registration = _registration(projection["extensions"], preregistration)
        snapshot = _snapshot(
            receipt, projection, registration, len(events),
            events_path=run_directory / "events.jsonl",
        )
        with Writer(stage, run_id) as writer:
            writer.run(
                run_id,
                {"workload": workload, "target": registration["evaluator"]["target"]},
            )
            writer.emit(
                run_id, f"hillclimb:{workload}", snapshot, delivery="authoritative"
            )
        stage.rename(endpoint)
    return snapshot


def _pending_object(path: Path) -> dict | None:
    try:
        return _object(path)
    except (FileNotFoundError, json.JSONDecodeError):
        # Hillclimb writes its exports directly to their final paths.
        return None


def _source_rows(
    source: Path, run: str, *, terminal: bool
) -> tuple[list[dict], list[bytes]]:
    try:
        with source.open("rb") as stream:
            data = stream.read(_MAX_JOURNAL_BYTES + 1)
    except FileNotFoundError:
        if terminal:
            raise
        return [], []
    if len(data) > _MAX_JOURNAL_BYTES:
        raise ValueError("Temper Glyph stream exceeds its byte limit")
    complete = data.rfind(b"\n") + 1
    if terminal and complete != len(data):
        raise ValueError("Terminal Temper Glyph stream ends with an incomplete event")
    lines = data[:complete].splitlines(keepends=True)
    events = [json.loads(line) for line in lines]
    if events and {event["run_id"] for event in events} != {run}:
        raise ValueError("Temper Glyph stream run does not match the expected run")
    if events and len({event["producer_id"] for event in events}) != 1:
        raise ValueError("Expected one Temper journal producer")
    return events, lines


def _file_identity(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _mirror_source(
    endpoint: Path, publisher: UUID, events: list[dict], lines: list[bytes]
) -> None:
    segments: dict[Path, list[bytes]] = {}
    directory = endpoint / "producers"
    for event, line in zip(events, lines, strict=True):
        producer = UUID(event["producer_id"])
        epoch = UUID(event["epoch"])
        if producer == publisher:
            raise ValueError("Temper journal uses the adapter producer identity")
        destination = directory / str(producer) / f"{epoch}.ndjson"
        segments.setdefault(destination, []).append(line)
    existing = {
        path
        for path in directory.glob("*/*.ndjson")
        if path.parent.name != str(publisher)
    }
    if not existing <= segments.keys():
        raise ValueError("Temper Glyph source no longer contains the mirrored journal")
    for destination, pending in segments.items():
        destination.parent.mkdir(exist_ok=True)
        expected = b"".join(pending)
        with destination.open("a+b") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            stream.seek(0)
            previous = stream.read(len(expected) + 1)
            if not expected.startswith(previous):
                raise ValueError(
                    "Temper Glyph source changed an already mirrored event"
                )
            if len(previous) != len(expected):
                stream.write(expected[len(previous) :])
                stream.flush()
                os.fsync(stream.fileno())


def _live_receipt(algorithm: str, events: list[dict]) -> dict:
    status = "running" if events else "awaiting_producer"
    stage = "seeding" if events else "awaiting_producer"
    incumbent = None
    for event in events:
        if event["delivery"] != "authoritative":
            continue
        body = event["body"]
        if event["kind"] == "policy_version":
            incumbent = body.get("policy_id")
        elif event["kind"] == "attempt" and not body["effect_id"].startswith("0:"):
            stage = "evaluating"
        elif event["kind"] == "hillclimb:operator_control":
            status = "paused" if body["state"] == "paused" else "running"
    return {
        "algorithm": algorithm,
        "status": status,
        "stage": stage,
        "champion_policy_id": incumbent,
    }


def _bound_follow(endpoint: Path, binding: dict, publisher: UUID, mode: str) -> dict:
    if not endpoint.exists():
        endpoint.mkdir(mode=0o700)
    path = endpoint / _FOLLOW_BINDING
    if path.exists():
        if _object(path) != binding:
            raise ValueError("Temper endpoint is bound to another run or algorithm")
    else:
        # The approved mount installs its view spec and observer lock before
        # the producer starts. Neither file contains producer events.
        mount_files = {".observer.lock", "synth-code-view.toml"}
        if any(child.name not in mount_files or child.is_symlink() or not child.is_file()
               for child in endpoint.iterdir()):
            raise ValueError(
                "Temper follow endpoint already contains an unrelated journal"
            )
        with TemporaryDirectory(
            prefix=".temper-bind-", dir=endpoint.parent
        ) as directory:
            staged = Path(directory) / _FOLLOW_BINDING
            staged.write_text(json.dumps(binding), encoding="utf-8")
            staged.rename(path)
    publisher_directory = endpoint / "producers" / str(publisher)
    for segment in publisher_directory.glob("*.ndjson"):
        with segment.open("rb") as stream:
            complete = stream.readline(_MAX_RECORD_BYTES + 1).endswith(b"\n")
        if not complete:
            continue
        projection = project(endpoint)
        run = binding["run_id"]
        if (
            projection["run_id"] != run
            or projection["records"][run]["body"]["workload"] != mode
        ):
            raise ValueError("Temper endpoint records do not match the bound run")
        return projection
    return {"records": {}, "extensions": []}


def _follow_bound(
    run_directory: Path, endpoint: Path, run_id: UUID, mode: str, timeout_seconds: float
) -> dict:
    algorithm = next(
        algorithm for algorithm, workload in _WORKLOAD.items() if workload == mode
    )
    run = str(run_id)
    binding = {
        "schema": "synth-code.temper-follow.v1",
        "run_id": run,
        "algorithm": algorithm,
    }
    publisher = uuid5(NAMESPACE_URL, f"synth-code/temper-glyph/{run}")
    projection = _bound_follow(endpoint, binding, publisher, mode)
    known_cursor = max(
        (
            event["body"]["cursor"]
            for event in projection["extensions"]
            if event["kind"] == f"hillclimb:{mode}"
            and event["producer_id"] == str(publisher)
        ),
        default=-1,
    )
    campaign_started = known_cursor > 0
    wait_seconds = (
        timeout_seconds
        if campaign_started
        else LIMITS.hillclimb_glyph_launch_wait_seconds
    )
    deadline = time.monotonic() + wait_seconds
    observed = None
    previous_files = None
    journal_path = run_directory / "glyph_temper.ndjson"
    receipt_path = run_directory / "receipt.json"
    preregistration_path = run_directory / "preregistration.json"
    plan_path = run_directory / "resolved_plan.json"
    input_paths = (journal_path, receipt_path, preregistration_path, plan_path)
    with Writer(endpoint, run_id, publisher) as writer:
        if run not in projection["records"]:
            writer.run(run_id, {"workload": mode})
        while time.monotonic() < deadline:
            files = tuple(map(_file_identity, input_paths))
            if files == previous_files:
                time.sleep(
                    min(_FOLLOW_INTERVAL_SECONDS, max(0.0, deadline - time.monotonic()))
                )
                continue
            previous_files = files
            receipt = _pending_object(receipt_path)
            terminal = receipt is not None
            events, lines = _source_rows(journal_path, run, terminal=terminal)
            preregistration = _pending_object(preregistration_path)
            plan = _pending_object(plan_path)
            if plan is not None and plan.get("algorithm") != algorithm:
                raise ValueError(
                    "Temper resolved plan does not match the expected algorithm"
                )
            if (
                preregistration is not None
                and preregistration.pop("run_id", None) != run
            ):
                raise ValueError(
                    "Temper preregistration does not match the expected run"
                )
            ready = bool(events) and plan is not None and preregistration is not None
            if ready and not campaign_started:
                campaign_started = True
                deadline = time.monotonic() + timeout_seconds
            if terminal:
                if (
                    not ready
                    or receipt["schema_version"] != "synth.run.receipt.v2"
                    or receipt["status"] not in _TERMINAL
                ):
                    raise ValueError(
                        "Expected a terminal Hillclimb AR run receipt and complete journal"
                    )
                if (
                    receipt["run_id"] != run
                    or receipt["algorithm"] != algorithm
                    or receipt["plan_digest_sha256"] != plan["plan_digest_sha256"]
                ):
                    raise ValueError(
                        "Terminal Temper receipt does not match the expected run or plan"
                    )
            cursor = 2 * len(events) + int(terminal) if ready else 0
            if ready and cursor < known_cursor:
                raise ValueError(
                    "Temper Glyph source rewound behind the published cursor"
                )
            fingerprint = (cursor, hashlib.sha256(b"".join(lines)).digest())
            if observed != fingerprint and (ready or known_cursor < 0):
                registration = _registration(events, preregistration) if ready else {}
                _mirror_source(
                    endpoint, publisher, events if ready else [], lines if ready else []
                )
                projection = project(endpoint)
                snapshot = _snapshot(
                    receipt
                    if terminal
                    else _live_receipt(algorithm, events if ready else []),
                    projection,
                    registration,
                    cursor,
                    events_path=run_directory / "events.jsonl" if terminal else None,
                )
                if cursor > known_cursor:
                    writer.emit(
                        run_id, f"hillclimb:{mode}", snapshot, delivery="authoritative"
                    )
                    known_cursor = cursor
                observed = fingerprint
                if terminal:
                    return snapshot
            time.sleep(
                min(_FOLLOW_INTERVAL_SECONDS, max(0.0, deadline - time.monotonic()))
            )
    outcome = "settle" if campaign_started else "start"
    raise TimeoutError(f"Timed out waiting for Temper run {run} to {outcome}")


def follow(
    run_directory: Path,
    endpoint: Path,
    *,
    expected_run: UUID,
    mode: str,
    timeout_seconds: float = _FOLLOW_TIMEOUT_SECONDS,
) -> dict:
    """Attach to an expected run, publish incremental evidence, and return its terminal board."""
    if mode not in _WORKLOAD.values():
        raise ValueError(f"Unknown Temper mode: {mode}")
    if (
        not math.isfinite(timeout_seconds)
        or not 0
        < timeout_seconds
        <= LIMITS.hillclimb_glyph_observer_timeout_max_seconds
    ):
        raise ValueError("Temper follow timeout is outside the observer limit")
    lock = endpoint.with_name(f".{endpoint.name}.temper-follow.lock")
    with lock.open("a+b") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _follow_bound(
            run_directory,
            endpoint,
            expected_run,
            mode,
            timeout_seconds,
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("endpoint", type=Path)
    parser.add_argument("--follow", action="store_true")
    parser.add_argument("--expected-run", type=UUID)
    parser.add_argument("--mode", choices=tuple(_WORKLOAD.values()))
    parser.add_argument(
        "--timeout-seconds", type=float, default=_FOLLOW_TIMEOUT_SECONDS
    )
    arguments = parser.parse_args()
    if arguments.follow:
        if arguments.expected_run is None or arguments.mode is None:
            parser.error("--follow requires --expected-run and --mode")
        follow(
            arguments.run_directory,
            arguments.endpoint,
            expected_run=arguments.expected_run,
            mode=arguments.mode,
            timeout_seconds=arguments.timeout_seconds,
        )
    else:
        if arguments.expected_run is not None or arguments.mode is not None:
            parser.error("--expected-run and --mode require --follow")
        publish(arguments.run_directory, arguments.endpoint)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
