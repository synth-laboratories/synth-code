"""Project one Hillclimb AR run directory into the AR run panel and Temper strip.

Inputs are the files the Hillclimb AR runner writes: ``events.jsonl`` (run
events), ``temper_transitions.jsonl`` (Temper transition receipts with the input
that drove them), the optional ``temper_checkpoint.json`` (machine state,
including the control epoch) and the final ``receipt.json``. Torn trailing
lines are skipped the same way the runner's own resume reader skips them.
"""

from __future__ import annotations

import json
import os
import re
import stat
from enum import StrEnum
from pathlib import Path

from synth_code_plugins._sdk.records import COUNT, NUMBER, record, sequence, text

__all__ = ["AR_SCHEMA", "ArInputError", "ArInputCode", "LaneState", "read_numbered_jsonl", "read_run"]

_FILE_BYTES_MAX = 4 * 1024 * 1024
_LANES_MAX = 32
_VERDICTS_MAX = 16
_REPLIES_MAX = 16
_REASON_CHARS = 200
_TERMINAL = frozenset({"completed", "cancelled", "failed"})
_DECISIONS_MAX = 8
_HYPOTHESIS_CHARS = 240
# Slot tags are ``r<step>-<worker>``; the seed slot is tagged ``seed``.
_WORKER_TAG = re.compile(r"^r\d+-(?P<worker>.+)$")
# Candidate policies append one ``[<tag>/<role>/step-<n>] <hypothesis>`` line per edit.
_HYPOTHESIS_LINE = re.compile(r"^\[(?P<tag>[^/\]]+)/[^\]]*\]\s*(?P<text>.+)$")
_PHASES = frozenset(
    {"init", "seeding", "running", "paused", "draining", "completed", "cancelled", "failed"}
)


class ArInputCode(StrEnum):
    NOT_RUN_DIRECTORY = "hillclimb_ar_not_run_directory"
    NOT_REGULAR_FILE = "hillclimb_ar_not_regular_file"
    TOO_LARGE = "hillclimb_ar_file_too_large"
    RUN_IDENTITY_CHANGED = "hillclimb_ar_run_identity_changed"
    PHASE_UNKNOWN = "hillclimb_ar_temper_phase_unknown"


class ArInputError(ValueError):
    def __init__(self, code: ArInputCode, cause: str) -> None:
        super().__init__(f"{code.value}: hillclimb-ar read_run: {cause}")
        self.code = code
        self.cause = cause


class LaneState(StrEnum):
    ACTIVE = "active"
    SETTLED = "settled"
    FAILED = "failed"
    ABANDONED = "abandoned"


class ArMode(StrEnum):
    SINGLE = "ar-single"
    SWARM = "ar-swarm"


class PauseState(StrEnum):
    RUNNING = "running"
    PAUSED = "paused"


_LANE = record(
    ("lane", "state"),
    lane=text(64),
    worker=text(64),
    state=text(16),
    step=COUNT,
    score=NUMBER,
    detail=text(_REASON_CHARS),
)
_VERDICT = record(
    ("policy", "verdict"),
    policy=text(96),
    verdict=text(32),
    reviewer=text(64),
    reason=text(_REASON_CHARS),
)
_STRIP = record(
    ("phase",),
    phase=text(16),  # validated against _PHASES in _strip
    dispatched=COUNT,
    settled=COUNT,
    active=COUNT,
    max_slots=COUNT,
    control_epoch=COUNT,
    seq=COUNT,
)
AR_SCHEMA = record(
    ("run", "status"),
    run=text(128),
    status=text(32),
    mode=text(16),
    topology=text(64),
    champion=text(96),
    champion_score=NUMBER,
    pause=text(16),
    pause_reason=text(96),
    stop_reason=text(64),
    lanes=sequence(_LANE, _LANES_MAX),
    verdicts=sequence(_VERDICT, _VERDICTS_MAX),
    replies=sequence(text(128), _REPLIES_MAX),
    temper=_STRIP,
    hypothesis=text(_HYPOTHESIS_CHARS),
    hypothesis_lane=text(64),
    decisions=sequence(text(128), _DECISIONS_MAX),
)


def _open(path: Path) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ArInputError(ArInputCode.NOT_REGULAR_FILE, f"{path.name}: {error}") from error
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ArInputError(ArInputCode.NOT_REGULAR_FILE, path.name)
        content = stream.read(_FILE_BYTES_MAX + 1)
    if len(content) > _FILE_BYTES_MAX:
        raise ArInputError(ArInputCode.TOO_LARGE, path.name)
    return content


def read_numbered_jsonl(path: Path) -> list[tuple[int, dict]] | None:
    """``(line, row)`` pairs with 1-based line numbers; ``None`` when the file is absent."""
    content = _open(path)
    if content is None:
        return None
    rows = []
    for number, line in enumerate(content.splitlines(), start=1):
        try:
            row = json.loads(line)
        except ValueError:
            continue  # torn trailing line from a live writer
        if isinstance(row, dict):
            rows.append((number, row))
    return rows


def _jsonl(path: Path) -> list[dict]:
    return [row for _, row in read_numbered_jsonl(path) or ()]


def _document(path: Path) -> dict | None:
    content = _open(path)
    if content is None:
        return None
    try:
        value = json.loads(content)
    except ValueError:
        return None  # an in-progress atomic replace is retried on the next poll
    return value if isinstance(value, dict) else None


def _lane_key(event: dict) -> str | None:
    # Settled events name the slot tag; failures carry both; restarts carry only the lane id.
    lane = event.get("slot_tag", event.get("tag", event.get("lane_id")))
    return None if lane is None else str(lane)


def _worker(lane: str) -> str:
    match = _WORKER_TAG.match(lane)
    return match["worker"] if match else lane


def _lane(lane: str, state: LaneState, **fields: object) -> dict:
    row = {"lane": lane, "worker": _worker(lane)[:64], "state": state.value}
    row.update({key: value for key, value in fields.items() if value is not None})
    return row


def read_run(path: Path) -> dict:
    """Fold the run directory into the ``hillclimb-ar-state`` payload."""
    if not path.is_dir():
        raise ArInputError(ArInputCode.NOT_RUN_DIRECTORY, str(path))
    events = _jsonl(path / "events.jsonl")
    transitions = _jsonl(path / "temper_transitions.jsonl")
    receipt = _document(path / "receipt.json")
    checkpoint = _document(path / "temper_checkpoint.json")

    run_ids = {event["run_id"] for event in events if isinstance(event.get("run_id"), str)}
    if len(run_ids) > 1:
        raise ArInputError(ArInputCode.RUN_IDENTITY_CHANGED, ", ".join(sorted(run_ids)))
    run = next(iter(run_ids), path.name)
    lanes: dict[str, dict] = {}
    verdicts: list[dict] = []
    replies: list[dict] = []
    payload: dict = {"run": run[:128], "status": "running", "pause": PauseState.RUNNING.value}
    for event in events:
        kind = event.get("kind")
        if isinstance(topology := event.get("topology"), str):
            payload["topology"] = topology.partition("@")[0][:64]
        lane = _lane_key(event)
        if kind == "slot_progress" and lane is not None:
            lanes.setdefault(lane, _lane(lane, LaneState.ACTIVE, step=event.get("step")))
        elif kind == "started" and "seed" in lanes:
            # The seed slot settles inside the runner before ``started``; it has no ``settled`` event.
            lanes["seed"] = _lane("seed", LaneState.SETTLED, step=0, score=event.get("seed_score"), detail="seed")
        elif kind == "settled" and lane is not None:
            lanes[lane] = _lane(
                lane, LaneState.SETTLED, step=event.get("step"), score=event.get("val_score"),
                detail=str(event.get("eval_status", ""))[:_REASON_CHARS],
            )
        elif kind == "lane_failed" and lane is not None:
            lanes[lane] = _lane(
                lane, LaneState.FAILED, step=event.get("step"),
                detail=f"{event.get('error_type', 'error')}: {event.get('error', '')}"[:_REASON_CHARS],
            )
        elif kind == "lane_abandoned_on_restart" and lane is not None:
            lanes[lane] = _lane(lane, LaneState.ABANDONED, step=event.get("step"))
        elif kind == "completed":
            if event.get("status") in _TERMINAL:
                payload["status"] = event["status"]
            if isinstance(event.get("reason"), str):
                payload["stop_reason"] = event["reason"][:64]
        elif kind == "champion_promoted":
            payload["champion"] = str(event.get("policy_id"))[:96]
            payload["champion_score"] = event.get("val_score")
        elif kind == "promotion_reviewed":
            verdicts.append({
                "policy": str(event.get("policy_id"))[:96],
                "verdict": str(event.get("verdict"))[:32],
                "reviewer": str(event.get("reviewer") or "")[:64],
                "reason": str(event.get("reason") or "")[:_REASON_CHARS],
            })
        elif kind == "reply_applied":
            step = event.get("step")
            reply = f"{event.get('operation_id')}" + (f" · step {step}" if isinstance(step, int) else "")
            replies.append(reply[:128])
        elif kind == "operator_paused":
            payload["pause"] = PauseState.PAUSED.value
            payload["pause_reason"] = str(event.get("reason"))[:96]
        elif kind == "operator_resumed":
            payload["pause"] = PauseState.RUNNING.value
            payload.pop("pause_reason", None)
        elif kind == "run_resumed":
            for abandoned in event.get("abandoned_lanes") or ():
                lanes[str(abandoned)] = _lane(str(abandoned), LaneState.ABANDONED)
    payload["lanes"] = list(lanes.values())[-_LANES_MAX:]
    payload["verdicts"] = verdicts[-_VERDICTS_MAX:]
    payload["replies"] = replies[-_REPLIES_MAX:]
    if (strip := _strip(transitions, checkpoint)) is not None:
        payload["temper"] = strip
        if strip["phase"] in {"completed", "cancelled", "failed"}:
            payload["status"] = strip["phase"]
        elif strip["phase"] == "paused":
            payload["pause"] = PauseState.PAUSED.value
    machine = (checkpoint or {}).get("machine") or {}
    workers = machine.get("max_workers")
    single = payload.get("topology", "single") == "single" and (not isinstance(workers, int) or workers <= 1)
    payload["mode"] = (ArMode.SINGLE if single else ArMode.SWARM).value
    if (hypothesis := _hypothesis(checkpoint)) is not None:
        payload["hypothesis_lane"], payload["hypothesis"] = hypothesis
    payload["decisions"] = _decisions(transitions)
    if receipt is not None:
        # The runner writes receipt.json once, after the run finalizes.
        status = receipt.get("status")
        if status in _TERMINAL:
            payload["status"] = status
        elif payload["status"] not in _TERMINAL:
            payload["status"] = "completed"
        if isinstance(receipt.get("stop_reason"), str):
            payload["stop_reason"] = receipt["stop_reason"][:64]
    return payload


def _strip(transitions: list[dict], checkpoint: dict | None) -> dict | None:
    if not transitions:
        return None
    last = transitions[-1]
    phase = last.get("after_phase", last.get("phase"))
    if phase not in _PHASES:
        raise ArInputError(ArInputCode.PHASE_UNKNOWN, repr(phase))
    strip = {"phase": phase, "seq": last.get("seq")}
    for target, keys in (
        ("dispatched", ("dispatched",)),
        ("settled", ("settled",)),
        ("active", ("active_lane_count", "active_lanes")),
        ("max_slots", ("max_slots",)),
    ):
        value = next((last[key] for key in keys if isinstance(last.get(key), int)), None)
        if value is not None:
            strip[target] = value
    machine = (checkpoint or {}).get("machine") or {}
    if isinstance(machine.get("control_epoch"), int):
        strip["control_epoch"] = machine["control_epoch"]
    if "max_slots" not in strip and isinstance(machine.get("max_slots"), int):
        strip["max_slots"] = machine["max_slots"]
    return {key: value for key, value in strip.items() if value is not None}


def _hypothesis(checkpoint: dict | None) -> tuple[str, str] | None:
    """The newest candidate's own edit line: what the run is currently testing."""
    candidates = (checkpoint or {}).get("candidates")
    if not isinstance(candidates, dict) or not candidates:
        return None
    # Newest first; the seed (keyed by digest) carries no edit line and is skipped.
    for candidate in reversed(candidates.values()):
        policy = candidate.get("policy") if isinstance(candidate, dict) else None
        lines = policy.splitlines() if isinstance(policy, str) else ()
        if lines and (match := _HYPOTHESIS_LINE.match(lines[-1].strip())):
            return match["tag"][:64], match["text"][:_HYPOTHESIS_CHARS]
    return None


def _decisions(transitions: list[dict]) -> list[str]:
    """The Temper machine's pending intents after its latest transition, in order."""
    if not transitions:
        return []
    queue = []
    for intent in transitions[-1].get("intents") or ():
        if not isinstance(intent, dict) or not isinstance(intent.get("kind"), str):
            continue
        parts = [intent["kind"]] + [
            f"{key.removesuffix('_num').removesuffix('_id')} {intent[key]}"
            for key in ("lane_id", "step_num", "final_phase", "stop_reason")
            if isinstance(intent.get(key), (int, str))
        ]
        queue.append(" · ".join(parts)[:128])
    return queue[:_DECISIONS_MAX]
