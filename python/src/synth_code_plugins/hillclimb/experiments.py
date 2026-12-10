"""Project pinned upstream gepa-ai callback receipts into the GEPA experiment panels.

Every row comes from a receipt: valset evaluations give candidate scores and
per-case scores, Pareto updates give the frontier, accept/reject/error
callbacks give decisions, and reflective datasets give evaluator feedback.
Repeated evaluations of one candidate on one case give the empirical noise
band; it stays ``unmeasured`` when no comparable repeats exist and is never
mixed with the runner's sealed held-out pairing.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from synth_code.evidence_refs import EvidenceRef, EvidenceSource
from synth_code.gepa_ai_receipts import Callback, Receipt, ReceiptError

from synth_code_plugins._sdk.records import COUNT, NUMBER, record, sequence, text

__all__ = [
    "EXPERIMENTS_SCHEMA",
    "ExperimentInputError",
    "InputCode",
    "board_from_receipts",
    "candidate_row_key",
    "cited_row_key",
    "read_receipts",
]

_SCHEMA_ID = "synth-code.gepa-ai-callback-receipts.v1"
_DOCUMENT_BYTES_MAX = 1024 * 1024
_CANDIDATES_MAX = 64
_CASES_MAX = 256
_FEEDBACK_CHARS = 240
_REASON_CHARS = 200


class InputCode(StrEnum):
    NOT_REGULAR_FILE = "hillclimb_receipts_not_regular_file"
    TOO_LARGE = "hillclimb_receipts_too_large"
    SCHEMA_UNSUPPORTED = "hillclimb_receipts_schema_unsupported"
    RECEIPT_INVALID = "hillclimb_receipts_receipt_invalid"
    CURSOR_ORDER = "hillclimb_receipts_cursor_order"


class ExperimentInputError(ValueError):
    """A receipts document the experiment panels refuse to project."""

    def __init__(self, code: InputCode, cause: str) -> None:
        super().__init__(f"{code.value}: hillclimb-experiments read_receipts: {cause}")
        self.code = code
        self.cause = cause


class Decision(StrEnum):
    SEED = "seed"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    INVALID = "invalid"


@dataclass(frozen=True, slots=True)
class Upstream:
    package: str
    version: str
    commit: str


_CANDIDATE = record(
    ("id", "decision"),
    id=text(32),
    decision={"enum": [item.value for item in Decision]},
    score=NUMBER,
    parents=text(64),
    iteration=COUNT,
    frontier={"type": "boolean"},
    reason=text(_REASON_CHARS),
    evidence=text(32),
)
_CASE = record(
    ("candidate", "case"),
    candidate=text(32),
    case=text(64),
    score=NUMBER,
    feedback=text(_FEEDBACK_CHARS),
)
_NOISE = record(
    ("state",),
    state={"enum": ["measured", "unmeasured"]},
    samples=COUNT,
    pairs=COUNT,
    spread=NUMBER,
    scope=text(96),
)
_HELD_OUT = record(
    ("candidate", "baseline", "mean_delta", "pairs"),
    candidate=text(32),
    baseline=text(32),
    mean_delta=NUMBER,
    pairs=COUNT,
    split=text(32),
)
EXPERIMENTS_SCHEMA = record(
    ("run", "status"),
    run=text(128),
    status=text(32),
    upstream=text(128),
    best=text(32),
    candidates=sequence(_CANDIDATE, _CANDIDATES_MAX),
    cases=sequence(_CASE, _CASES_MAX),
    noise=_NOISE,
    held_out=_HELD_OUT,
)


def _read(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError as error:
        raise ExperimentInputError(InputCode.NOT_REGULAR_FILE, str(error)) from error
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ExperimentInputError(InputCode.NOT_REGULAR_FILE, str(path))
        content = stream.read(_DOCUMENT_BYTES_MAX + 1)
    if len(content) > _DOCUMENT_BYTES_MAX:
        raise ExperimentInputError(InputCode.TOO_LARGE, f"{len(content)} bytes")
    document = json.loads(content)
    if not isinstance(document, dict) or document.get("schema") != _SCHEMA_ID:
        raise ExperimentInputError(InputCode.SCHEMA_UNSUPPORTED, str(path))
    return document


def read_receipts(path: Path) -> tuple[dict, list[Receipt]]:
    document = _read(path)
    try:
        receipts = [Receipt.from_json(raw) for raw in document["receipts"]]
    except (KeyError, ReceiptError) as error:
        raise ExperimentInputError(InputCode.RECEIPT_INVALID, str(error)) from error
    cursors = [receipt.cursor for receipt in receipts]
    if cursors != sorted(set(cursors)):
        raise ExperimentInputError(InputCode.CURSOR_ORDER, "cursors must strictly increase")
    return document, receipts


_CANDIDATE_INDEX = re.compile(r"0|[1-9][0-9]*")


def candidate_row_key(index: int) -> str:
    """The experiments row key of GEPA candidate ``index`` (upstream ``candidate_idx``)."""
    return f"c{index}"


def cited_row_key(ref: EvidenceRef) -> str | None:
    """The experiments row a notice's ref selects, or ``None`` when no row is keyed by it.

    A receipts ref names upstream's ``candidate_idx`` (``candidate=2``, what
    ``hillclimb_evidence cite_candidate`` matches); its row is ``candidate_row_key`` (``c2``).
    Research-log lines and Glyph seqs key no experiments row.
    """
    if ref.source is not EvidenceSource.RECEIPTS or not isinstance(ref.locator, str):
        return None
    if not _CANDIDATE_INDEX.fullmatch(ref.locator):
        return None
    return candidate_row_key(int(ref.locator))



def _row_ids(event: dict) -> dict[str, str]:
    """Map a valset case id to its dataset row id when upstream published outputs."""
    outputs = event.get("outputs_by_val_id") or {}
    return {
        case: output["row_id"]
        for case, output in outputs.items()
        if isinstance(output, dict) and isinstance(output.get("row_id"), str)
    }


def board_from_receipts(document: dict, receipts: list[Receipt]) -> dict:
    """Fold receipts into the ``hillclimb-experiments-state`` payload."""
    candidates: dict[int, dict] = {}
    cases: dict[tuple[int, str], dict] = {}
    rejected: list[dict] = []
    frontier: set[int] = set()
    best: int | None = None
    # (candidate, case text) -> scores; used for the repeat-noise band.
    repeats: dict[tuple[int, str], list[float]] = {}
    text_row: dict[str, str] = {}
    feedback: dict[str, str] = {}
    status = "running"
    for receipt in receipts:
        event = receipt.event
        callback = receipt.callback
        if callback is Callback.VALSET_EVALUATED:
            index = event["candidate_idx"]
            parents = event.get("parent_ids") or []
            row = candidates.setdefault(index, {"id": candidate_row_key(index)})
            row |= {
                "decision": row.get("decision", Decision.SEED.value if not parents else Decision.ACCEPTED.value),
                "score": event.get("average_score"),
                "parents": ",".join(candidate_row_key(parent) for parent in parents),
                "iteration": event.get("iteration"),
                "evidence": f"cursor {receipt.cursor}",
            }
            row_ids = _row_ids(event)
            for case, score in (event.get("scores_by_val_id") or {}).items():
                cases[(index, case)] = {
                    "candidate": candidate_row_key(index),
                    "case": row_ids.get(case, f"val:{case}"),
                    "score": score,
                }
        elif callback is Callback.CANDIDATE_ACCEPTED:
            index = event["new_candidate_idx"]
            candidates.setdefault(index, {"id": candidate_row_key(index)})["decision"] = Decision.ACCEPTED.value
        elif callback is Callback.CANDIDATE_REJECTED:
            rejected.append({
                "id": f"i{event['iteration']}",
                "decision": Decision.REJECTED.value,
                # Upstream's subsample score is a minibatch sum, not comparable with the
                # valset mean in ``score``; it stays in the upstream reason text only.
                "iteration": event["iteration"],
                "reason": str(event.get("reason", ""))[:_REASON_CHARS],
                "evidence": f"cursor {receipt.cursor}",
            })
        elif callback is Callback.ERROR:
            exception = event.get("exception") or {}
            rejected.append({
                "id": f"i{event.get('iteration', '?')}",
                "decision": Decision.INVALID.value,
                "iteration": event.get("iteration"),
                "reason": f"{exception.get('type', 'error')}: {exception.get('message', '')}"[:_REASON_CHARS],
                "evidence": f"cursor {receipt.cursor}",
            })
        elif callback is Callback.PARETO_FRONT_UPDATED:
            frontier = set(event.get("new_front") or ())
        elif callback is Callback.EVALUATION_END:
            index = event.get("candidate_idx")
            for trajectory, score in zip(event.get("trajectories") or (), event.get("scores") or ()):
                if isinstance(trajectory, dict) and isinstance(trajectory.get("row_id"), str):
                    text_row[str(trajectory.get("text"))] = trajectory["row_id"]
                    repeats.setdefault((index, trajectory["row_id"]), []).append(score)
        elif callback is Callback.REFLECTIVE_DATASET_BUILT:
            for entries in (event.get("dataset") or {}).values():
                for entry in entries:
                    row_id = text_row.get(str(entry.get("Inputs")))
                    if row_id is not None and isinstance(entry.get("Feedback"), str):
                        feedback[row_id] = entry["Feedback"][:_FEEDBACK_CHARS]
        elif callback is Callback.OPTIMIZATION_END:
            status = "completed"
            best = event.get("best_candidate_idx")
    for index, row in candidates.items():
        row["frontier"] = index in frontier
    case_rows = []
    for row in cases.values():
        if (note := feedback.get(row["case"])) is not None:
            row["feedback"] = note
        case_rows.append(row)
    upstream = document.get("upstream", {})
    payload: dict = {
        "run": f"gepa-ai:{document.get('recording', {}).get('seed', '?')}:{upstream.get('commit', '?')[:12]}",
        "status": status,
        "upstream": f"{upstream.get('package', '?')} {upstream.get('version', '?')} @{upstream.get('commit', '?')[:12]}",
        "candidates": ([candidates[key] for key in sorted(candidates)] + rejected)[:_CANDIDATES_MAX],
        "cases": case_rows[:_CASES_MAX],
        "noise": _noise(repeats),
    }
    if best is not None:
        payload["best"] = candidate_row_key(best)
    if (held_out := _held_out(document.get("heldout"))) is not None:
        payload["held_out"] = held_out
    return payload


def _noise(repeats: dict[tuple[int, str], list[float]]) -> dict:
    spreads = [max(scores) - min(scores) for scores in repeats.values() if len(scores) > 1]
    if not spreads:
        return {"state": "unmeasured", "scope": "no candidate re-evaluated on the same case"}
    return {
        "state": "measured",
        "samples": sum(len(scores) for scores in repeats.values() if len(scores) > 1),
        "pairs": len(spreads),
        "spread": max(spreads),
        "scope": "same candidate, same minibatch case",
    }


def _held_out(raw: object) -> dict | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("best_scores"), dict):
        return None
    best, seed = raw["best_scores"], raw.get("seed_scores") or {}
    shared = sorted(best.keys() & seed.keys())
    if not shared:
        return None
    return {
        "candidate": candidate_row_key(raw["best_candidate_idx"]),
        "baseline": candidate_row_key(0),
        "mean_delta": sum(best[key] - seed[key] for key in shared) / len(shared),
        "pairs": len(shared),
        "split": str(raw.get("split", "held_out"))[:32],
    }
