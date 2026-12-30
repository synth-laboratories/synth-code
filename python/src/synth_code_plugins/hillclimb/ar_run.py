"""Project one Hillclimb AR run directory into the AR run panel and Temper strip.

Inputs are the files the Hillclimb AR runner writes: ``events.jsonl`` (run
events), ``temper_transitions.jsonl`` (Temper transition receipts with the input
that drove them), the optional ``temper_checkpoint.json`` (machine state,
including the control epoch) and the final ``receipt.json``. The result additionally
requires a matching ``resolved_plan.json`` and checkpoint. Torn trailing
lines are skipped the same way the runner's own resume reader skips them.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from enum import StrEnum
from pathlib import Path

from synth_code_plugins._sdk.records import COUNT, NUMBER, record, sequence, text

__all__ = ["AR_SCHEMA", "ArInputCode", "ArInputError", "LaneState", "ResultEvidence", "read_numbered_jsonl", "read_run"]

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


class ResultEvidence(StrEnum):
    VERIFIED = "verified"
    PENDING = "pending"
    MISMATCH = "mismatch"
    INELIGIBLE = "ineligible"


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
    result_evidence={"type": "string", "enum": list(map(str, ResultEvidence))},
    result_digest=text(71),
    result_plan=text(71),
    result_metric=text(96),
    result_direction={"type": "string", "enum": ["higher", "lower"]},
    result_evaluator=text(71),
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
    return _rows(content)[0]


def _unique_fields(fields: list[tuple[str, object]]) -> dict:
    result = dict(fields)
    if len(result) != len(fields):
        raise ValueError("duplicate JSON field")
    return result


def _finite_number(raw: str) -> float:
    number = float(raw)
    if not math.isfinite(number):
        raise ValueError("non-finite JSON number")
    return number


def _document(content: bytes | None) -> dict | None:
    if content is None:
        return None
    try:
        value = json.loads(
            content.decode("utf-8"),
            object_pairs_hook=_unique_fields,
            parse_float=_finite_number,
            parse_constant=_finite_number,
        )
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _rows(content: bytes) -> tuple[list[tuple[int, dict]], bool]:
    # Live panels can show complete rows while the evidence gate waits for a clean journal.
    rows = []
    complete = content.endswith(b"\n")
    for number, line in enumerate(content.splitlines(), start=1):
        row = _document(line)
        if row is None:
            complete = False
        else:
            rows.append((number, row))
    return rows, complete


def _journal(path: Path) -> tuple[list[dict], bool]:
    content = _open(path)
    if content is None:
        return [], False
    rows, complete = _rows(content)
    return [row for _, row in rows], complete


def _digest(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


def _canonical_digest(document: dict, omitted: tuple[str, ...]) -> str:
    body = {key: value for key, value in document.items() if key not in omitted}
    return _digest(json.dumps(body, sort_keys=True, separators=(",", ":")).encode())


_JOURNAL_FIELDS = ("algorithm_id", "kind", "seq", "timestamp_utc", "topology")


def _consistent_registration(path: Path, event: dict) -> bool:
    # Exports can contain just the journal copy. If the runner's frozen file is also
    # present, a disagreement means we cannot establish which evaluator was used.
    raw = _open(path / "preregistration.json")
    if raw is None:
        return True
    registration = _document(raw)
    return registration is not None and _canonical_digest(registration, ()) == _canonical_digest(event, _JOURNAL_FIELDS)


def _matches_plan(plan: dict, receipt: dict) -> bool:
    if plan.get("schema_version") != "synth.run.resolved-plan.v2":
        return False
    keys = ("algorithm", "optimizer_type", "topology", "topology_spec_id", "plan_digest_sha256")
    if any(plan.get(key) != receipt.get(key) for key in keys):
        return False
    return _canonical_digest(plan, ("plan_digest_sha256",)) == plan.get("plan_digest_sha256")


def _matches_journal(events: list[dict], receipt: dict) -> bool:
    algorithm = receipt.get("algorithm")
    topology = receipt.get("topology_spec_id")
    if algorithm not in ("autoresearch", "autoresearch-swarms"):
        return False
    if not isinstance(topology, str) or topology.partition("@")[0] != receipt.get("topology"):
        return False
    for index, event in enumerate(events, 1):
        if (
            type(event.get("seq")) is not int
            or event["seq"] != index
            or event.get("run_id") != receipt["run_id"]
            or event.get("algorithm_id") != algorithm
            or event.get("topology") != topology
        ):
            return False
    terminal = [event for event in events if event.get("kind") == "completed"]
    if len(terminal) != 1 or terminal[0] is not events[-1] or len(events) < 2:
        return False
    final = terminal[0]
    return (
        events[-2].get("kind") == "temper_transition"
        and events[-2].get("phase") == "completed"
        and final.get("status") == "completed"
        and isinstance(final.get("reason"), str)
        and final["reason"] == receipt.get("stop_reason")
        and final.get("policy_id") == receipt["champion_policy_id"]
        and _same_score(final.get("val_score"), receipt["best_score"])
    )


def _same_score(value: object, score: float) -> bool:
    # The JSON reader rejects non-finite floats. Booleans compare equal to 0 and 1.
    return type(value) in (int, float) and value == score


def _accepted_review(events: list[dict], promotion: dict) -> bool:
    # A swarm may reject a better raw score. Only the review of the promoted slot counts.
    champion, slot = promotion["policy_id"], promotion["slot_tag"]
    reviews = [
        event
        for event in events
        if event.get("kind") == "promotion_reviewed"
        and (event.get("policy_id") == champion or event.get("slot_tag") == slot)
    ]
    if (
        type(promotion.get("step")) is not int
        or len(reviews) not in (1, 2)
        or not _same_score(reviews[-1].get("val_score"), promotion["val_score"])
    ):
        return False
    for index, review in enumerate(reviews):
        if (
            review.get("slot_tag") != slot
            or review.get("policy_id") != champion
            or not isinstance(review.get("reviewer"), str)
            or not review["reviewer"].strip()
            or type(review.get("step")) is not int
            or review["step"] != promotion["step"]
            or review["seq"] >= promotion["seq"]
            or review.get("preregistration_digest") != events[0].get("digest")
            or review.get("verdict") != ("accept" if review is reviews[-1] else "rerun")
            or type(review.get("review_round")) is not int
            or review["review_round"] != index
        ):
            return False
    first = reviews[0].get("scores")
    if not isinstance(first, list) or len(first) != 1 or not _same_score(first[0], reviews[0].get("val_score")):
        return False
    reruns = [
        event
        for event in events
        if event.get("kind") == "candidate_rerun"
        and (event.get("policy_id") == champion or event.get("slot_tag") == slot)
    ]
    if len(reviews) == 1:
        return not reruns
    if len(reruns) != 1:
        return False
    return _accepted_rerun(reviews[0], reruns[0], reviews[1], events[0].get("criterion"))


def _accepted_rerun(first: dict, rerun: dict, final: dict, criterion: object) -> bool:
    # Hillclimb permits one rerun and promotes using the worse of the two measurements.
    scores = rerun.get("scores")
    reviewed = final.get("scores")
    if (
        not isinstance(criterion, dict)
        or criterion.get("direction") not in ("maximize", "minimize")
        or not first["seq"] < rerun["seq"] < final["seq"]
        or type(rerun.get("step")) is not int
        or any(rerun.get(key) != first[key] for key in ("slot_tag", "policy_id", "step"))
        or rerun.get("status") != "ok"
        or not isinstance(scores, list)
        or len(scores) != 2
        or not isinstance(reviewed, list)
        or len(reviewed) != 2
        or not _same_score(first.get("val_score"), scores[0])
        or any(type(value) not in (int, float) for value in scores)
        or not all(_same_score(value, score) for value, score in zip(reviewed, scores, strict=True))
    ):
        return False
    conservative = max(scores) if criterion["direction"] == "minimize" else min(scores)
    return _same_score(rerun.get("val_score"), conservative) and _same_score(final["val_score"], conservative)


def _matches_transitions(events: list[dict], transitions: list[dict], machine: dict) -> bool:
    recorded = [e for e in events if e.get("kind") == "temper_transition"]
    if not transitions or len(transitions) != len(recorded):
        return False
    if type(machine.get("version")) is not int or machine["version"] != len(transitions):
        return False
    phase = "init"
    promoted = []
    for seq, (row, event) in enumerate(zip(transitions, recorded, strict=True), 1):
        data = row.get("input")
        if (
            type(row.get("seq")) is not int
            or row["seq"] != seq
            or type(row.get("before_version")) is not int
            or row["before_version"] != seq - 1
            or type(row.get("after_version")) is not int
            or row["after_version"] != seq
            or row.get("before_phase") != phase
            or phase in _TERMINAL
            or not isinstance(row.get("after_phase"), str)
            or row["after_phase"] not in _PHASES
            or row["after_phase"] != event.get("phase")
            or type(event.get("temper_seq")) is not int
            or event["temper_seq"] != seq
            or not isinstance(data, dict)
            or row.get("input_kind") != data.get("kind")
            or type(data.get("promoted")) is not bool
        ):
            return False
        phase = row["after_phase"]
        if data["promoted"]:
            promoted.append(data)
    promotions = [e for e in events if e.get("kind") == "champion_promoted"]
    return (
        len(promoted) == len(promotions)
        and machine.get("champion_tag") == promotions[-1]["slot_tag"]
        and all(
            data.get("kind") == "slot_settled"
            and data.get("tag") == promotion.get("slot_tag")
            and _same_score(data.get("score"), promotion.get("val_score"))
            for data, promotion in zip(promoted, promotions, strict=True)
        )
    )


def _matches_promotion(events: list[dict], receipt: dict) -> bool:
    champion = receipt["champion_policy_id"]
    score = receipt["best_score"]
    promotion = next((e for e in reversed(events) if e.get("kind") == "champion_promoted"), None)
    if not promotion or promotion.get("policy_id") != champion:
        return False
    slot = promotion.get("slot_tag")
    if not isinstance(slot, str) or not slot or not _same_score(promotion.get("val_score"), score):
        return False
    if not _accepted_review(events, promotion):
        return False
    metric = events[0].get("criterion")
    if not isinstance(metric, dict) or not isinstance(metric.get("primary_metric"), str):
        return False
    measurements = [
        e
        for e in events
        if e.get("kind") == "objective_measured"
        and e.get("evidence_id") == f"{slot}:{champion}"
        and e.get("objective_id") == metric["primary_metric"]
    ]
    settled = [e for e in events if e.get("kind") == "settled" and e.get("slot_tag") == slot]
    if len(measurements) != 1 or len(settled) != 1:
        return False
    measurement, evaluation = measurements[0], settled[0]
    return (
        promotion["seq"] < measurement["seq"] < evaluation["seq"]
        and measurement.get("schema_version") == "hillclimb.objective-measurement.v1"
        and measurement.get("measurement_kind") == "promotion"
        and measurement.get("split") == "verification"
        # AR v1 records dimensionless verification scores with an explicit empty unit.
        and measurement.get("unit") == ""
        and metric.get("unit", "") == ""
        and _same_score(measurement.get("value"), score)
        and evaluation.get("promoted") is True
        and evaluation.get("eval_status") == "ok"
        and _same_score(evaluation.get("val_score"), score)
    )


def _matches_checkpoint(checkpoint: dict, registration: dict, receipt: dict) -> bool:
    # Temper's plan_digest belongs to preregistration, distinct from the resolved plan.
    machine = checkpoint.get("machine")
    candidates = checkpoint.get("candidates")
    champion = receipt["champion_policy_id"]
    candidate = receipt.get("best_candidate_map")
    accepted = checkpoint.get("critic_accepted")
    withheld = checkpoint.get("critic_withheld")
    scores = checkpoint.get("val_scores")
    metrics = checkpoint.get("metrics")
    measured = metrics.get(champion) if isinstance(metrics, dict) else None
    return (
        checkpoint.get("schema") == "hillclimb.temper-checkpoint.v1"
        and checkpoint.get("run_id") == receipt["run_id"]
        and registration.get("kind") == "preregistered"
        and registration.get("schema") == "hillclimb.temper-preregistration.v1"
        and registration.get("digest") == _canonical_digest(registration, (*_JOURNAL_FIELDS, "digest"))
        and checkpoint.get("preregistration_digest") == registration["digest"]
        and isinstance(registration.get("plan_digest"), str)
        and checkpoint.get("plan_digest") == registration["plan_digest"]
        and isinstance(machine, dict)
        and machine.get("phase") == "completed"
        and machine.get("stop_reason") == receipt["stop_reason"]
        and _same_score(machine.get("champion_score"), receipt["best_score"])
        and isinstance(accepted, list)
        and champion in accepted
        and isinstance(withheld, list)
        and champion not in withheld
        and isinstance(scores, dict)
        and _same_score(scores.get(champion), receipt["best_score"])
        and isinstance(measured, dict)
        and _same_score(measured.get(registration["criterion"]["primary_metric"]), receipt["best_score"])
        and checkpoint.get("champion_id") == champion
        and _same_score(checkpoint.get("champion_score"), receipt["best_score"])
        and isinstance(candidates, dict)
        and isinstance(candidate, dict)
        and candidates.get(champion) == candidate == receipt.get("best_candidate")
    )


def _result_evidence(
    path: Path,
    payload: dict,
    events: list[dict],
    transitions: list[dict],
    complete: bool,
    checkpoint: dict | None,
    receipt: dict | None,
    raw: bytes | None,
) -> ResultEvidence:
    """Prove local artifact consistency. These files do not attest producer authenticity."""
    status = receipt.get("status") if receipt else None
    machine = (checkpoint or {}).get("machine")
    if isinstance(machine, dict) and machine.get("phase") in ("failed", "cancelled"):
        return ResultEvidence.INELIGIBLE
    if status in ("failed", "cancelled", "stopped", "in_doubt") or payload["status"] in ("failed", "cancelled"):
        return ResultEvidence.INELIGIBLE
    if any(e.get("kind") == "completed" and e.get("status") in ("failed", "cancelled") for e in events):
        return ResultEvidence.INELIGIBLE
    if raw is None:
        return ResultEvidence.PENDING
    if receipt is None or status != "completed" or receipt.get("schema_version") != "synth.run.receipt.v2":
        return ResultEvidence.MISMATCH
    run = receipt.get("run_id")
    champion = receipt.get("champion_policy_id")
    score = receipt.get("best_score")
    if (
        not isinstance(run, str)
        or not run.strip()
        or run != payload["run"]
        or not isinstance(champion, str)
        or not champion.strip()
        or champion != payload.get("champion")
        or receipt.get("fell_back_to_seed") is not False
        or type(score) not in (int, float)
        or not _same_score(payload.get("champion_score"), score)
        or not complete
        or not _matches_journal(events, receipt)
        or not _matches_promotion(events, receipt)
    ):
        return ResultEvidence.MISMATCH
    plan_raw = _open(path / "resolved_plan.json")
    if plan_raw is None:
        return ResultEvidence.PENDING
    plan = _document(plan_raw)
    if (
        plan is None
        or not _matches_plan(plan, receipt)
        or not _consistent_registration(path, events[0])
        or checkpoint is None
        or not _matches_checkpoint(checkpoint, events[0], receipt)
        or not _matches_transitions(events, transitions, checkpoint["machine"])
    ):
        return ResultEvidence.MISMATCH
    return _publish_result(payload, events[0], receipt, raw)


def _publish_result(payload: dict, registration: dict, receipt: dict, raw: bytes) -> ResultEvidence:
    criterion = registration["criterion"]
    metric = criterion["primary_metric"]
    direction = criterion.get("direction")
    evaluator = registration.get("evaluator")
    digest = evaluator.get("digest") if isinstance(evaluator, dict) else None
    if (
        not re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", metric)
        or direction not in ("maximize", "minimize")
        or not isinstance(digest, str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
    ):
        return ResultEvidence.MISMATCH
    payload["result_metric"] = metric
    payload["result_direction"] = "higher" if direction == "maximize" else "lower"
    payload["result_evaluator"] = digest
    payload["result_digest"] = _digest(raw)
    payload["result_plan"] = receipt["plan_digest_sha256"]
    return ResultEvidence.VERIFIED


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
    events, events_complete = _journal(path / "events.jsonl")
    transitions, transitions_complete = _journal(path / "temper_transitions.jsonl")
    raw = _open(path / "receipt.json")
    receipt = _document(raw)
    checkpoint = _document(_open(path / "temper_checkpoint.json"))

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
            if isinstance(event.get("status"), str) and event["status"] in _TERMINAL:
                payload["status"] = event["status"]
            if isinstance(event.get("reason"), str):
                payload["stop_reason"] = event["reason"][:64]
        elif kind == "champion_promoted":
            payload["champion"] = str(event.get("policy_id"))[:96]
            score = event.get("val_score")
            payload["champion_score"] = score if type(score) in (int, float) else None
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
    machine = (checkpoint or {}).get("machine")
    if not isinstance(machine, dict):
        machine = {}
    workers = machine.get("max_workers")
    single = payload.get("topology", "single") == "single" and (not isinstance(workers, int) or workers <= 1)
    payload["mode"] = (ArMode.SINGLE if single else ArMode.SWARM).value
    if (hypothesis := _hypothesis(checkpoint)) is not None:
        payload["hypothesis_lane"], payload["hypothesis"] = hypothesis
    payload["decisions"] = _decisions(transitions)
    payload["result_evidence"] = _result_evidence(
        path, payload, events, transitions, events_complete and transitions_complete, checkpoint, receipt, raw,
    ).value
    if receipt is not None:
        # The runner writes receipt.json once, after the run finalizes.
        status = receipt.get("status")
        if isinstance(status, str) and status in _TERMINAL:
            payload["status"] = status
        if isinstance(receipt.get("stop_reason"), str):
            payload["stop_reason"] = receipt["stop_reason"][:64]
    return payload


def _strip(transitions: list[dict], checkpoint: dict | None) -> dict | None:
    if not transitions:
        return None
    last = transitions[-1]
    phase = last.get("after_phase", last.get("phase"))
    if not isinstance(phase, str) or phase not in _PHASES:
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
    machine = (checkpoint or {}).get("machine")
    if not isinstance(machine, dict):
        machine = {}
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
