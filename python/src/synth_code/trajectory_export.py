"""Read-only projections of a bounded, committed journal prefix."""

from __future__ import annotations

import math
import os
import tempfile
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from synth_glyph import Writer

from .history import completed_receipt, events
from .history_wire import input_text, message_text, turn_steps
from .native import product_version
from .redact import redact
from .side_quiet import is_quiet_side_message

__all__ = ["JournalProjector", "export_atif", "export_glyph", "sync_parent"]

_TERMINATION = {"completed": "completed", "failed": "error", "cancelled": "cancelled"}
_USAGE_FIELDS = ("input_tokens", "output_tokens", "total_tokens")
_GRADE_KINDS = frozenset(
    {"experiment.paired_grade", "experiment.paired_grade.recorded", "hillclimb.grade.recorded"}
)


def _run_id(client) -> UUID:
    return uuid5(NAMESPACE_URL, f"synth-code/journal/{client.state.resolve()}/{client.run}")


def _cursor(client) -> int:
    if client.viewer is not None:
        raise ValueError("Journal trajectory projections require the owning session")
    return client.snapshot()["cursor"]


def _quantity(value, unit: str, reason: str) -> dict:
    if type(value) in (int, float) and math.isfinite(value):
        return {"kind": "measured", "unit": unit, "value": value}
    return {"kind": "unavailable", "reason": reason, "blame": "journal"}


def _glyph_grade(writer: Writer, run: UUID, event: dict) -> None:
    payload = event["payload"]
    pair = payload["pair"]
    metric = pair["metric"]
    disposition = pair["disposition"]
    unit = payload.get("unit", metric)
    for arm in ("baseline", "candidate"):
        subject = uuid5(run, f"grade/{event['seq']}/{arm}")
        writer.measurement(
            subject,
            {
                "name": f"{metric} {arm}",
                "value": _quantity(pair[arm], unit, disposition),
                "imported": "synth-code-journal",
                "journal_sequence": event["seq"],
            },
        )


def _glyph_steps(client, writer: Writer, run: UUID, event: dict, attempt: UUID) -> None:
    receipt = completed_receipt(client, event)
    for ordinal, step in enumerate(turn_steps(receipt)):
        usage = step.get("usage")
        model = step.get("model")
        for field in _USAGE_FIELDS:
            value = usage.get(field) if isinstance(usage, dict) else None
            if type(value) is not int or value < 0:
                value = None
            subject = uuid5(run, f"step/{attempt}/{ordinal}/{field}")
            writer.measurement(
                subject,
                {
                    "attempt": str(attempt),
                    "name": field,
                    "model": model,
                    "step": ordinal,
                    "value": _quantity(value, "tokens", "unreported"),
                    "imported": "synth-code-journal",
                    "journal_sequence": event["seq"],
                },
            )


def _project_event(client, writer: Writer, run: UUID, event: dict) -> None:
    kind = event["kind"]
    if kind in _GRADE_KINDS:
        _glyph_grade(writer, run, event)
        return
    if kind not in {"turn.reserved", "turn.finished"}:
        return
    turn = event["turn"]
    if not isinstance(turn, str) or not turn:
        raise ValueError(f"Journal turn identity missing at #{event['seq']}")
    request = uuid5(run, f"request/{turn}")
    attempt = uuid5(run, f"attempt/{turn}")
    metadata = {"imported": "synth-code-journal", "journal_sequence": event["seq"]}
    if kind == "turn.reserved":
        writer.request(request, metadata | {"operation": "expand"})
        writer.attempt(attempt, metadata | {"request": str(request)})
        return
    outcome = event["payload"]["outcome"]["kind"]
    writer.finish(attempt, metadata | {"termination": _TERMINATION[outcome]})
    if outcome == "completed" and event["payload"].get("receipt_ref") is not None:
        _glyph_steps(client, writer, run, event, attempt)


class JournalProjector:
    """Advance a single producer over committed journal cursors."""

    def __init__(self, client, scratch: Path):
        self.client = client
        self.run = _run_id(client)
        self.writer = Writer(scratch, self.run, uuid5(self.run, "journal-projector"))
        self.path = Path(self.writer.stream.name)
        self.cursor = 0

    def __enter__(self):
        try:
            os.fchmod(self.writer.stream.fileno(), 0o600)
            self.writer.run(self.run, {"imported": "synth-code-journal"})
        except BaseException:
            self.writer.stream.close()
            raise
        return self

    def __exit__(self, *_):
        self.writer.stream.close()

    def update(self) -> int:
        cursor = _cursor(self.client)
        if cursor < self.cursor:
            raise ValueError("Glyph journal projection cursor moved backwards")
        if cursor == self.cursor:
            return cursor
        for event in events(self.client, after=self.cursor, until=cursor):
            _project_event(self.client, self.writer, self.run, event)
        self.cursor = cursor
        return cursor


def sync_parent(destination: Path) -> None:
    directory_fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def export_glyph(client, destination: Path) -> dict:
    """Create one sealed producer projection without overwriting any export."""
    if client.viewer is not None:
        raise ValueError("Journal trajectory projections require the owning session")
    destination = destination.absolute()
    with tempfile.TemporaryDirectory(prefix=".glyph-", dir=destination.parent) as temporary:
        with JournalProjector(client, Path(temporary)) as projector:
            cursor = projector.update()
        os.link(projector.path, destination)
        sync_parent(destination)
    return {"run_id": str(projector.run), "journal_cursor": cursor, "path": str(destination)}


def export_atif(client) -> dict:
    """Render committed user and agent messages to Harbor ATIF v1.8, with known secrets masked."""
    cursor = _cursor(client)
    steps = []
    for event in events(client, until=cursor):
        kind = event["kind"]
        payload = event["payload"]
        if kind == "input.received":
            role, text = "user", input_text(payload["parts"])
        elif kind == "message.completed" and not is_quiet_side_message(payload):
            role, text = "agent", message_text(client, payload)
        else:
            continue
        steps.append(
            {
                "step_id": len(steps) + 1,
                "source": role,
                "timestamp": event["at"],
                "message": redact(text)[0],
                "extra": {"journal_sequence": event["seq"]},
            }
        )
    if not steps:
        raise ValueError("ATIF export requires at least one committed message")
    return {
        "schema_version": "ATIF-v1.8",
        "session_id": str(_run_id(client)),
        "agent": {"name": "synth-code", "version": product_version()},
        "steps": steps,
        "extra": {"journal_cursor": cursor},
    }
