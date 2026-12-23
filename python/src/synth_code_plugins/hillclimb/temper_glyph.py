"""Publish Hillclimb Temper evidence while preserving producer identities."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, UUID, uuid5

from synth_glyph import Writer
from synth_glyph.cli import project

from synth_code.limits import LIMITS

from .temper_run_board import RunBoard, read_run_board
from .temper_snapshot import build_snapshot

__all__ = ["follow", "publish"]

_WORKLOAD = {"autoresearch": "ar-single", "autoresearch-swarms": "ar-swarm"}
_TERMINAL = {"completed", "failed", "cancelled", "in_doubt", "stopped"}
_MAX_RECORD_BYTES = LIMITS.hillclimb_glyph_record_bytes_max
_MAX_JOURNAL_BYTES = 32 * _MAX_RECORD_BYTES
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
        snapshot = build_snapshot(
            receipt, projection, registration, len(events),
            read_run_board(run_directory), events_path=run_directory / "events.jsonl",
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


def _run_ended(alive: Path) -> bool:
    """Whether the run process let go of the lock it holds for as long as it lives.

    A run started without owner controls has no such file, and nothing is claimed about it.
    """
    try:
        held = os.open(alive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(held, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(held)
    return True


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


def _live_receipt(algorithm: str, events: list[dict], board: RunBoard) -> dict:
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
    if board.pause_reason is not None:
        status = "paused"
    if board.stale:
        status = "stale"
    if board.leader is not None:
        incumbent = board.leader.candidate
    receipt = {
        "algorithm": algorithm,
        "status": status,
        "stage": stage,
        "champion_policy_id": incumbent,
    }
    if board.spent_micros is not None:
        receipt["spent_usd_micros"] = {"state": "measured", "value": board.spent_micros}
    return receipt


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
    published = None
    previous_files = None
    journal_path = run_directory / "glyph_temper.ndjson"
    receipt_path = run_directory / "receipt.json"
    preregistration_path = run_directory / "preregistration.json"
    plan_path = run_directory / "resolved_plan.json"
    input_paths = (
        journal_path, receipt_path, preregistration_path, plan_path,
        run_directory / "events.jsonl", run_directory / "owner_control_applied.json",
    )
    with Writer(endpoint, run_id, publisher) as writer:
        if run not in projection["records"]:
            writer.run(run_id, {"workload": mode})
        while time.monotonic() < deadline:
            # Read before the receipt: a run writes its receipt first and lets go second.
            ended = _run_ended(run_directory / "owner_control.alive")
            files = (ended, *map(_file_identity, input_paths))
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
            board = read_run_board(run_directory) if ready else RunBoard()
            if ended and not terminal:
                board.lose_contact()
            # Every count only grows, so the cursor rises on a worker's step or an owner's control.
            # At one count a lost run follows the live one, and its receipt follows both.
            count = len(events) + board.events + board.controls_applied
            cursor = 3 * count + (2 if terminal else int(ended)) if ready else 0
            if ready and count < known_cursor // 3:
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
                snapshot = build_snapshot(
                    receipt
                    if terminal
                    else _live_receipt(algorithm, events if ready else [], board),
                    projection,
                    registration,
                    cursor,
                    board,
                    events_path=run_directory / "events.jsonl" if terminal else None,
                )
                # A worker's repeated heartbeat raises the cursor without changing the board.
                shown = (len(events), terminal, snapshot | {"cursor": None})
                if cursor > known_cursor and shown != published:
                    writer.emit(
                        run_id, f"hillclimb:{mode}", snapshot, delivery="authoritative"
                    )
                    known_cursor, published = cursor, shown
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
