"""Fold a Hillclimb Temper run's own events into what the AR boards show beside its attempts.

``events.jsonl`` is the run's authority for who is working, what the critic decided and
which candidate leads; ``temper_checkpoint.json`` holds the change each settled worker
recorded. A value neither file holds stays ``None``.
"""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from synth_code.limits import LIMITS

__all__ = [
    "LaneState",
    "Review",
    "RunBoard",
    "RunBoardCode",
    "RunBoardError",
    "SlotFacts",
    "Verdict",
    "policy_diff",
    "read_run_board",
]

_BYTES_MAX = 32 * LIMITS.hillclimb_glyph_record_bytes_max
_SLOT_TAG = re.compile(r"^r\d+-(?P<worker>.+)$")
# A loopback worker records its change as the policy's last line, ``[<tag>/<role>/step-<n>] <change>``.
_EDIT_LINE = re.compile(r"^\[[^\]]+/step-\d+\]\s*(?P<change>.+)$")
_EVENTS = "events.jsonl"
_CHECKPOINT = "temper_checkpoint.json"
# Written by the running process itself (backend/synth_hillclimb_temper_control.py).
_CONTROL = "owner_control_applied.json"
_CONTROLS = {None: ("pause", "cancel"), "pause": ("resume", "cancel"), "resume": ("pause", "cancel"), "cancel": ()}


class RunBoardCode(StrEnum):
    TOO_LARGE = "temper_board_file_too_large"
    NOT_JSON = "temper_board_line_not_json"
    FIELD_INVALID = "temper_board_field_invalid"


class RunBoardError(ValueError):
    def __init__(self, code: RunBoardCode, cause: str) -> None:
        super().__init__(f"{code.value}: temper_glyph read_run_board: {cause}")
        self.code = code
        self.cause = cause


class LaneState(StrEnum):
    WORKING = "working"
    SETTLED = "settled"
    FAILED = "failed"
    CANCELLED = "cancelled"
    DISQUALIFIED = "disqualified"
    STALE = "stale"  # was working when the run process ended without a receipt


class Verdict(StrEnum):
    ACCEPT = "accept"
    REJECT = "reject"
    RERUN = "rerun"


_ENDED = {
    "ok": LaneState.SETTLED,
    "cancelled": LaneState.CANCELLED,
    "disqualified": LaneState.DISQUALIFIED,
}


@dataclass(frozen=True, slots=True)
class Leader:
    candidate: str
    score: float | None
    slot: str | None  # None: the seed


@dataclass(slots=True)
class SlotFacts:
    """One worker's one step, from its first progress event to its result."""

    slot: str
    step: int
    state: LaneState
    seq: int
    activity: str | None = None
    model: str | None = None
    score: float | None = None
    failure: str | None = None
    change: str | None = None
    candidate: str | None = None
    policy: str | None = None
    baseline: Leader | None = None  # the leader this result was compared with
    cost_usd: float | None = None  # the worker's last reported spend; None: it reported none

    @property
    def worker(self) -> str:
        match = _SLOT_TAG.match(self.slot)
        return match["worker"] if match else self.slot


@dataclass(frozen=True, slots=True)
class Review:
    """One critic decision about one measured candidate."""

    seq: int
    slot: str
    candidate: str
    score: float | None
    scores: tuple[float, ...]
    verdict: Verdict
    reason: str
    reviewer: str | None
    leader: Leader | None  # the shared best when the critic decided


@dataclass(slots=True)
class RunBoard:
    slots: dict[tuple[int, str], SlotFacts] = field(default_factory=dict)
    reviews: list[Review] = field(default_factory=list)
    leader: Leader | None = None
    minimize: bool = False
    split: str | None = None  # the split every promotion score is measured on
    phase: str | None = None
    stop_reason: str | None = None
    pause_reason: str | None = None
    spent_micros: int | None = None
    events: int = 0
    controls: tuple[str, ...] = ()  # what the running process says the owner can ask for
    controls_applied: int = 0
    heard_at: str | None = None  # when the run wrote its last event
    stale: bool = False

    def lose_contact(self) -> None:
        """The run process is gone and left no receipt: nothing here is live any more."""
        self.stale = True
        self.controls = ()
        self.pause_reason = None
        for slot in self.slots.values():
            if slot.state is LaneState.WORKING:
                slot.state, slot.activity = LaneState.STALE, None

    def workers(self) -> dict[str, list[SlotFacts]]:
        """Each worker's steps in order; workers keep a fixed order as results arrive."""
        grouped: dict[str, list[SlotFacts]] = {}
        for (step, _), slot in sorted(self.slots.items()):
            if step > 0:
                grouped.setdefault(slot.worker, []).append(slot)
        return dict(sorted(grouped.items()))

    def disagreements(self) -> list[Review]:
        """Final reviews where the critic and the score, or two scores, point different ways."""
        final = {(review.slot, review.candidate): review for review in self.reviews}
        return [
            review
            for review in final.values()
            if len(set(review.scores)) > 1
            or (review.verdict is not Verdict.ACCEPT and self._beats(review))
        ]

    def _beats(self, review: Review) -> bool:
        if review.score is None or review.leader is None or review.leader.score is None:
            return False
        if self.minimize:
            return review.score < review.leader.score
        return review.score > review.leader.score

    def next_decision(self) -> str | None:
        if self.pause_reason is not None:
            return f"Paused: {self.pause_reason}"
        if self.phase is None or self.phase in {"completed", "cancelled", "failed"}:
            return None
        running = [slot.slot for slot in self.slots.values() if slot.state is LaneState.WORKING]
        if not running or self.leader is None:
            return None
        best = self.leader.candidate[:16]
        if self.phase == "draining":
            return f"Final choice after {', '.join(running)} ({self.stop_reason})"
        return f"Compare {', '.join(running)} with {best}"


def _lines(path: Path) -> list[Mapping[str, object]]:
    """Complete rows only: a live writer may leave a torn last line."""
    try:
        with path.open("rb") as stream:
            data = stream.read(_BYTES_MAX + 1)
    except FileNotFoundError:
        return []
    if len(data) > _BYTES_MAX:
        raise RunBoardError(RunBoardCode.TOO_LARGE, path.name)
    rows = []
    for number, line in enumerate(data[: data.rfind(b"\n") + 1].splitlines(), 1):
        try:
            row = json.loads(line)
        except ValueError as error:
            raise RunBoardError(RunBoardCode.NOT_JSON, f"{path.name}:{number}") from error
        if not isinstance(row, dict):
            raise RunBoardError(RunBoardCode.FIELD_INVALID, f"{path.name}:{number} is not an object")
        rows.append(row)
    return rows


def _text(row: Mapping[str, object], key: str) -> str | None:
    value = row.get(key)
    if value is not None and not isinstance(value, str):
        raise RunBoardError(RunBoardCode.FIELD_INVALID, f"seq {row.get('seq')}: {key} is not text")
    return value or None


def _required(row: Mapping[str, object], key: str) -> str:
    value = _text(row, key)
    if value is None:
        raise RunBoardError(RunBoardCode.FIELD_INVALID, f"seq {row.get('seq')}: {key} is missing")
    return value


def _count(row: Mapping[str, object], key: str) -> int:
    value = row.get(key)
    if type(value) is not int:
        raise RunBoardError(RunBoardCode.FIELD_INVALID, f"seq {row.get('seq')}: {key} is not a count")
    return value


def _number(value: object) -> float | None:
    return float(value) if type(value) in (int, float) else None


def _cost(row: Mapping[str, object]) -> float | None:
    value = row.get("cost_usd")
    if value is None:
        return None
    if type(value) not in (int, float) or not 0 <= value < float("inf"):
        raise RunBoardError(RunBoardCode.FIELD_INVALID, f"seq {row.get('seq')}: cost_usd {value!r}")
    return float(value)


def _verdict(row: Mapping[str, object]) -> Verdict:
    value = _required(row, "verdict")
    try:
        return Verdict(value)
    except ValueError as error:
        raise RunBoardError(
            RunBoardCode.FIELD_INVALID, f"seq {row.get('seq')}: verdict {value!r}"
        ) from error


def _apply(board: RunBoard, row: Mapping[str, object]) -> None:
    kind = _required(row, "kind")
    if kind == "preregistered":
        criterion = row.get("criterion")
        board.minimize = isinstance(criterion, dict) and criterion.get("direction") == "minimize"
        board.leader = Leader(_required(row, "baseline_policy_id"), None, None)
    elif kind == "started":
        score = _number(row.get("seed_score"))
        if board.leader is not None:
            board.leader = Leader(board.leader.candidate, score, None)
        seed = board.slots.get((0, "seed"))
        if seed is not None:
            seed.state, seed.score = LaneState.SETTLED, score
    elif kind == "objective_measured":
        board.split = _required(row, "split")
    elif kind == "slot_progress":
        step, slot = _count(row, "step"), _required(row, "slot_tag")
        cost, before = _cost(row), board.slots.get((step, slot))
        if cost is None and before is not None:
            cost = before.cost_usd
        board.slots[(step, slot)] = SlotFacts(
            slot, step, LaneState.WORKING, _count(row, "seq"),
            activity=_text(row, "last_action"), model=_text(row, "model"), cost_usd=cost,
        )
    elif kind == "settled":
        step, slot = _count(row, "step"), _required(row, "slot_tag")
        status = _required(row, "eval_status")
        facts = board.slots.setdefault((step, slot), SlotFacts(slot, step, LaneState.WORKING, 0))
        facts.seq = _count(row, "seq")
        facts.state = _ENDED.get(status, LaneState.FAILED)
        facts.score = _number(row.get("val_score"))
        facts.candidate = _text(row, "candidate_id") or facts.candidate
        facts.activity = None
        if facts.baseline is None:
            facts.baseline = board.leader
        if facts.state is LaneState.FAILED:
            facts.failure = status
        if type(row.get("spent_micros")) is int:
            board.spent_micros = _count(row, "spent_micros")
    elif kind == "lane_failed":
        step, slot = _count(row, "step"), _required(row, "tag")
        facts = board.slots.setdefault((step, slot), SlotFacts(slot, step, LaneState.FAILED, 0))
        facts.seq, facts.state, facts.activity = _count(row, "seq"), LaneState.FAILED, None
        facts.failure = f"{_required(row, 'error_type')}: {_text(row, 'error') or 'no message'}"
    elif kind == "lane_abandoned_on_restart":
        for tag in row.get("slot_tags") or ():
            facts = board.slots.get((_count(row, "step"), str(tag)))
            if facts is not None:
                facts.state, facts.activity = LaneState.CANCELLED, None
    elif kind == "promotion_reviewed":
        slot = _required(row, "slot_tag")
        facts = board.slots.get((_count(row, "step"), slot))
        if facts is not None:
            facts.baseline, facts.candidate = board.leader, _required(row, "policy_id")
        scores = tuple(score for value in row.get("scores") or () if (score := _number(value)) is not None)
        board.reviews.append(Review(
            _count(row, "seq"), slot, _required(row, "policy_id"), _number(row.get("val_score")),
            scores, _verdict(row), _required(row, "reason"),
            _text(row, "reviewer"), board.leader,
        ))
    elif kind == "champion_promoted":
        board.leader = Leader(
            _required(row, "policy_id"), _number(row.get("val_score")), _required(row, "slot_tag")
        )
    elif kind == "temper_transition":
        board.phase = _required(row, "phase")
        machine = row.get("temper")
        board.stop_reason = _text(machine, "stop_reason") if isinstance(machine, dict) else None
    elif kind == "operator_paused":
        board.pause_reason = _required(row, "reason")
    elif kind == "operator_resumed":
        board.pause_reason = None


def _recorded_changes(path: Path) -> Iterable[tuple[tuple[int, str], str | None, str | None]]:
    try:
        document = json.loads(path.read_bytes())
    except FileNotFoundError:
        return
    except ValueError as error:
        raise RunBoardError(RunBoardCode.NOT_JSON, path.name) from error
    for outcome in document.get("outcomes", ()):
        policy = _text(outcome, "policy_code")
        edit = _EDIT_LINE.match(policy.splitlines()[-1]) if policy else None
        change = _text(outcome, "summary") if edit is None else edit["change"]
        yield (_count(outcome, "step"), _required(outcome, "tag")), change, policy


def policy_diff(board: RunBoard, facts: SlotFacts) -> list[str] | None:
    """The worker's policy against the leader it was compared with; ``None`` unless both are kept."""
    if facts.policy is None or facts.baseline is None or facts.baseline.slot is None:
        return None
    before = next(
        (slot.policy for slot in board.slots.values() if slot.slot == facts.baseline.slot), None
    )
    if before is None:
        return None
    rows = difflib.unified_diff(before.splitlines(), facts.policy.splitlines(), lineterm="", n=1)
    return [row[: LIMITS.gepa_ai_glyph_diff_line_chars] for row in rows][
        : LIMITS.gepa_ai_glyph_diff_lines
    ]


def _apply_control(board: RunBoard, path: Path) -> None:
    try:
        answer = json.loads(path.read_bytes())
    except FileNotFoundError:
        return  # the run was started without owner controls
    except ValueError as error:
        raise RunBoardError(RunBoardCode.NOT_JSON, path.name) from error
    control = _text(answer, "control")
    if control not in _CONTROLS:
        raise RunBoardError(RunBoardCode.FIELD_INVALID, f"{path.name}: control {control!r}")
    board.controls = _CONTROLS[control]
    board.controls_applied = _count(answer, "seq") + 1  # the first answer counts too
    if control == "pause":
        board.pause_reason = "you asked"


def read_run_board(run_directory: Path) -> RunBoard:
    board = RunBoard()
    for row in _lines(run_directory / _EVENTS):
        _apply(board, row)
        board.events += 1
        board.heard_at = _text(row, "timestamp_utc") or board.heard_at
    _apply_control(board, run_directory / _CONTROL)
    for key, change, policy in _recorded_changes(run_directory / _CHECKPOINT):
        if (facts := board.slots.get(key)) is not None:
            facts.change, facts.policy = change, policy
    return board
