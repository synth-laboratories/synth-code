"""Compact experiment status and local inspection of recorded rollout evidence."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from math import isclose
from pathlib import Path
from typing import Any

from .cells import sanitize_text
from .terminal_automations import _append_wrapped, _format_aligned_row
from .terminal_dock import Line, Segment
from .terminal_pins import Pin, read_pin, update_pin
from .trial_answers import ExperimentRow, ExperimentsDisclosureProjection, cause_line, model_line

__all__ = ["EvidenceCursor", "progress_lines", "render_rhodes_detail", "replay_matches", "rollouts", "trace_summary"]

# Reserve most rows for the transcript. Above the composer show at most the
# three trials that need attention first. F5 owns the complete list.
_VISIBLE_TRIALS = 3


def progress_lines(
    trials: ExperimentsDisclosureProjection, *, width: int, room: int, stale: bool,
) -> list[Line]:
    if not trials.enabled or not trials.rows or room < 5:
        return []
    if stale:
        return [(Segment("Experiments · stale", "task-failed"),)]
    failed = [row for row in trials.rows if row.state == "failed"]
    active = [row for row in trials.rows if row.active]
    if not (active or failed):
        return []
    budget = min(_VISIBLE_TRIALS, room // 5)
    visible = (failed + active)[:budget]
    if room >= 15 and len(visible) < budget:
        visible.extend([r for r in trials.rows if not r.active and r.state != "failed"][:budget - len(visible)])
    return [_progress(item, width) for item in visible]


def _progress(item: ExperimentRow, width: int) -> Line:
    style = {"running": "task-running", "failed": "task-failed", "completed": "task-done"}.get(item.state, "muted")
    count = f"{item.finished}/{item.total}" if item.total > 0 else "—"
    badge = f"{count}  {item.state_label}"
    label = sanitize_text(item.id + item.answers_from.said)
    return (Segment(_format_aligned_row("  ", label, badge, width), style),)


def rollouts(detail: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    trace = detail.get("trace")
    if not isinstance(trace, Sequence) or isinstance(trace, (str, bytes)):
        return []
    # Rhodes exports its SQLite INTEGER column directly. Accept the two
    # recorded values without treating other numbers or strings as verdicts.
    steps = []
    for row in trace:
        if not isinstance(row, Mapping):
            continue
        matched = row.get("matched")
        if type(matched) is int and matched in (0, 1):
            row = {**row, "matched": bool(matched)}
        steps.append(row)
    return steps


def _number(step: Mapping[str, Any]) -> int | None:
    value = step.get("step")
    return value + 1 if type(value) is int and value >= 0 else None


def _digest(row: Mapping[str, Any], trial_hash: str) -> str:
    data = json.dumps([trial_hash, dict(row)], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def replay_matches(trial: Mapping[str, Any], controller: object, reply: Mapping[str, Any]) -> bool:
    """An affirmative replay belongs to the exact decision now on screen."""
    if not isinstance(controller, Mapping) or reply.get("parity") is not True:
        return False
    if controller.get("schema") != "orchestra.rhodes.receipt.v1":
        return False
    if controller.get("trial_digest") != trial.get("hash"):
        return False
    for key in ("trial_digest", "state_digest"):
        digest = controller.get(key)
        if not isinstance(digest, str) or len(digest) != 64 or not set(digest) <= set("0123456789abcdef"):
            return False
    finished, total = trial.get("finished"), trial.get("total")
    if type(finished) is not int or type(total) is not int or not 0 <= finished <= total or not total:
        return False
    if finished and type(trial.get("score")) not in (float, int):
        return False
    # Start dispatches step zero. Each observation commits the next decision.
    match trial.get("state"):
        case "completed" if finished == total:
            action, step, sequence = "complete", None, finished + 1
        case "running" if finished < total:
            action, step, sequence = "dispatch", finished, finished + 1
        case "cancelled" | "failed" | "unknown" if finished < total:
            action, step, sequence = "cancelled", None, finished + 2
        case _:
            return False
    if controller.get("decision") != action or type(controller.get("sequence")) is not int:
        return False
    if controller["sequence"] != sequence or "step" not in controller:
        return False
    if type(controller["step"]) is not type(step) or controller["step"] != step:
        return False
    # JSON equality distinguishes integer sequence or step values from booleans.
    return json.dumps(reply, sort_keys=True) == json.dumps({**controller, "parity": True}, sort_keys=True)


@dataclass(slots=True)
class EvidenceCursor:
    """A single local bookmark, anchored to a trial and the observed rollout."""

    index: int = 0
    pin: Pin | None = None
    path: Path | None = None
    trial_hash: str = ""
    selected: tuple[str, int] | None = None

    def restore(self, trial: str, steps: Sequence[Mapping[str, Any]], trial_hash: str) -> str:
        notice = self._load_pin()
        self.trial_hash = trial_hash
        requested = self.selected if self.selected and self.selected[0] == trial else None
        if requested is None and self.pin and self.pin[0] == trial:
            requested = self.pin[:2]
        if requested is None:
            self._select(trial, steps, 0)
        else:
            matches = [i for i, step in enumerate(steps) if _number(step) == requested[1]]
            self.selected = requested
            self.index = matches[0] if len(matches) == 1 else -1
        return notice

    def _select(self, trial: str, steps: Sequence[Mapping[str, Any]], index: int) -> None:
        self.index = index
        number = _number(steps[index]) if steps else None
        self.selected = (trial, number) if number is not None else None

    def _load_pin(self) -> str:
        if self.path is not None:
            try:
                self.pin = read_pin(self.path)
            except (OSError, ValueError, RecursionError):
                self.pin = None
                return "Pin unreadable"
        return ""

    def navigate(self, key: int | str, trial: str, steps: Sequence[Mapping[str, Any]]) -> str:
        if not steps:
            return "No recorded rollouts"
        self.index = min(self.index, len(steps) - 1)
        if key == "c":
            for distance in range(1, len(steps) + 1):
                index = (self.index + distance) % len(steps)
                if steps[index].get("matched") is False:
                    self._select(trial, steps, index)
                    return ""
            return "No recorded misses"
        if key in ("[", "]"):
            delta = -1 if key == "[" else 1
            self._select(trial, steps, min(len(steps) - 1, max(0, self.index + delta)))
            return ""
        if self.index < 0:
            return "Rollout identity unavailable"
        step = steps[self.index]
        number = _number(step)
        if step.get("trial", trial) != trial:
            return "Rollout identity unavailable"
        if not trial or number is None or sum(_number(row) == number for row in steps) != 1:
            return "Rollout identity unavailable"
        if self.selected is not None and self.selected != (trial, number):
            return "Rollout identity unavailable"
        self.selected = trial, number
        removing = self.pin is not None and self.pin[:2] == (trial, number)
        pin = None if removing else (trial, number, _digest(step, self.trial_hash))
        if self.path is None:
            self.pin = pin
        else:
            try:
                self.pin, notice = update_pin(self.path, expected=self.pin, new=pin)
            except BlockingIOError:
                return "Pin busy"
            except (OSError, ValueError, RecursionError):
                return "Pin update failed"
            if notice:
                return notice
        return "Unpinned" if removing else f"Pinned · Rollout {number}"

    def selection_warning(self, trial: str, steps: Sequence[Mapping[str, Any]]) -> str:
        if self.index >= 0 or not self.selected or self.selected[0] != trial:
            return ""
        number = self.selected[1]
        if self.pin and self.pin[:2] == self.selected:
            return ""
        repeated = any(_number(step) == number for step in steps)
        return f"{'Ambiguous' if repeated else 'Missing'} · Rollout {number}"

    def status(self, trial: str, steps: Sequence[Mapping[str, Any]]) -> str:
        if self.pin is None or self.pin[0] != trial:
            return ""
        _, number, snapshot = self.pin
        found = [step for step in steps if _number(step) == number]
        state = "Missing" if not found else "Pinned" if len(found) == 1 and _digest(found[0], self.trial_hash) == snapshot else "Changed"
        return f"{state} · Rollout {number}"

    def label(self, index: int, step: Mapping[str, Any]) -> str:
        outcome = step.get("matched")
        verdict = "Passed" if outcome is True else "Missed" if outcome is False else "Unscored"
        elapsed = step.get("elapsed_ms")
        duration = f" · {elapsed} ms" if type(elapsed) is int and elapsed >= 0 else ""
        marker = "› " if self.index == index else "  "
        return f"{marker}Rollout {_number(step) or '—'} · {verdict}{duration}"


def trace_summary(trial: Mapping[str, Any], steps: list[Mapping[str, Any]]) -> tuple[str, str]:
    finished, total = trial.get("finished"), trial.get("total")
    score = trial.get("score")
    if type(finished) is int and len(steps) != finished:
        return "task-failed", f"Trace incomplete · {len(steps)}/{finished} recorded"
    indices = [step.get("step") for step in steps]
    if any(type(i) is not int or i < 0 for i in indices) or len(set(indices)) != len(steps):
        return "task-failed", "Trace identity mismatch"
    if any(step.get("trial", trial.get("id")) != trial.get("id") for step in steps):
        return "task-failed", "Trace identity mismatch"
    if type(finished) is int and any(i >= finished for i in indices):
        return "task-failed", "Trace incomplete"
    if type(total) is int and type(finished) is int and (
        finished > total or (trial.get("state") == "completed" and total != finished)
    ):
        return "task-failed", "Trace incomplete"
    if score is not None:
        valid = type(score) in (int, float) and 0 <= score <= 1
        observed = [row["matched"] for row in steps if type(row.get("matched")) is bool]
        if not valid or not steps or len(observed) != len(steps) or not isclose(sum(observed) / len(steps), score):
            return "task-failed", "Score and trace disagree"
    counts = [str(n) if type(n) is int and n >= 0 else "—" for n in (finished, total)]
    formatted = "—" if score is None else f"{round(score * 100)}%"
    return "detail", f"{'/'.join(counts)} rollouts · Exact match {formatted}"


def _controls(rows: list[tuple[str, str]], actions: list[str], width: int) -> None:
    """Wrap between shortcuts, keeping each key beside its action."""
    line = ""
    for action in actions:
        if line and len(line) + 3 + len(action) > width:
            _append_wrapped(rows, "status", line, width)
            line = ""
        line = f"{line} · {action}" if line else action
    if line:
        _append_wrapped(rows, "status", line, width)


def render_rhodes_detail(
    detail: Mapping[str, Any], width: int, *, cursor: EvidenceCursor | None = None,
    controls: bool = True, replay_status: str | None = None,
) -> list[tuple[str, str]]:
    cursor = cursor or EvidenceCursor()
    trial = detail.get("trial") if isinstance(detail.get("trial"), Mapping) else detail
    state, identity = str(trial.get("state", "unknown")), str(trial.get("id", ""))
    rows = [("brand", _format_aligned_row("", identity, state.capitalize(), width))]
    steps = rollouts(detail)
    pin = cursor.status(identity, steps)
    if pin and not pin.startswith("Pinned"):
        _append_wrapped(rows, "task-failed", pin, width)
    if warning := cursor.selection_warning(identity, steps):
        _append_wrapped(rows, "task-failed", warning, width)
    _append_wrapped(rows, *trace_summary(trial, steps), width)
    if cause := cause_line(trial):
        _append_wrapped(rows, "task-failed", cause, width)
    if replay_status:
        style = "task-done" if replay_status.startswith("Replay verified") else "task-failed"
        _append_wrapped(rows, style, replay_status, width)
    actions = ["v verify replay"]
    if controls:
        actions.append("r reconcile")
        if state == "running":
            actions.append("x cancel")
            if len(" · ".join(actions)) > width:
                actions.reverse()  # Keep the stop action on the first page in a short pane.
    _controls(rows, actions, width)
    if trial.get("model"):
        _append_wrapped(rows, "muted", model_line(trial, steps), width)
    if isinstance(ctrl := detail.get("orchestra"), Mapping):
        decision = str(ctrl.get("decision", "")).capitalize()
        _append_wrapped(rows, "detail", f"Controller · {decision} · #{ctrl.get('sequence', '—')}", width)
    if pin.startswith("Pinned"):
        _append_wrapped(rows, "brand", pin, width)
    if steps:
        _append_wrapped(rows, "muted", "[ ] rollout · c miss · Space pin", width)
    for index, step in enumerate(steps):
        style = "selection" if cursor.index == index else "task-failed" if step.get("matched") is False else "muted"
        _append_wrapped(rows, style, cursor.label(index, step), width)
    return rows
