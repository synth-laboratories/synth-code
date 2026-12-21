"""Write a ``workspace_evaluate`` run's scores as Glyph v2 rows for the runtime's bridge (SYN-6431).

Each evaluation is one producer under the run's evaluation Glyph directory
(``<state>/workspace-evaluations/<sha256(run)>/glyph/producers/<operation>/1.ndjson``), the
path the runtime derives at settle and follows as the stream ``native-workspace``. Every finite
number of a split's summary becomes a ``measurement`` named ``<split>.<field>``. The run subject
is never finalized: later evaluations of the run keep extending the same stream.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from enum import StrEnum
from pathlib import Path

SCHEMA = "synth.trace-stream-event.v2"
EPOCH = "1"
_EVALUATIONS_DIR = "workspace-evaluations"
_PRODUCER_SUFFIX = ".ndjson"


class Split(StrEnum):
    """The evaluator splits whose scores reach the stream. Held-out never reaches core's receipt."""

    TRAIN = "train"
    HELDOUT = "heldout"


def glyph_root(state: Path, run: str) -> Path:
    return state / _EVALUATIONS_DIR / hashlib.sha256(run.encode()).hexdigest() / "glyph"


def _measurements(scores: dict[Split, dict]) -> list[tuple[str, float]]:
    rows = []
    for split in Split:
        summary = scores.get(split)
        if summary is None:
            continue
        for field, value in sorted(summary.items()):
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                rows.append((f"{split.value}.{field}", float(value)))
    return rows


def write_evaluation(state: Path, run: str, operation: str, scores: dict[Split, dict], *, immutable=False) -> Path:
    """Write one evaluation's producer file atomically; returns the run's Glyph root."""
    if Split.TRAIN not in scores:
        raise ValueError("workspace_evaluation_train_missing")
    root = glyph_root(state, run)
    producer = root / "producers" / operation
    producer.mkdir(mode=0o700, parents=True, exist_ok=True)
    subject = f"evaluation/{operation}"
    rows = [{"kind": "request", "subject": subject, "body": {"operation": "workspace.evaluate"}}]
    rows += [
        {"kind": "measurement", "subject": subject,
         "body": {"name": name, "value": {"kind": "measured", "value": value, "unit": "score"}}}
        for name, value in _measurements(scores)
    ]
    lines = [
        json.dumps({"schema": SCHEMA, "run_id": run, "producer_id": operation, "epoch": EPOCH, "seq": seq, **row},
                   allow_nan=False, sort_keys=True)
        for seq, row in enumerate(rows, start=1)
    ]
    target = producer / (EPOCH + _PRODUCER_SUFFIX)
    staged = producer / (EPOCH + ".tmp")
    content = "".join(line + "\n" for line in lines)
    if immutable and target.exists():
        # Replaying a completed evaluation must not reset its age or replace its measurements.
        if target.stat().st_size != len(content) or target.read_text() != content:
            raise ValueError("workspace_evaluation_conflict")
        return root
    staged.write_text(content)
    os.replace(staged, target)
    return root
