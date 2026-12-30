"""Measured pairs from a Core command. Keep sample summaries separate from plan status."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from hashlib import sha256
from typing import Any

from .limits import LIMITS

KIND = "research.comparison"
REJECTED = "research.comparison.rejected"
KINDS = (KIND, REJECTED)

# A rejection applies to one output. A later command in the same turn may
# produce a valid card for this question or an entirely different one.
_ISSUES = {
    "paired_extra_output": ("Extra command output", "This command printed extra output alongside the measurements."),
    "paired_missing_rows": ("No pairs in this output", "This command omitted the individual measurements."),
    "paired_invalid_rows": ("Invalid comparison output", "This command didn’t return a valid set of matched pairs."),
    "paired_sample_mismatch": ("Pair IDs differ", "The IDs differ from the selected comparison."),
}


def sample_reference(value: object) -> dict[str, int | str]:
    """The owner selects a receipt. Only the runtime can supply its expected IDs."""
    if (not isinstance(value, dict) or set(value) != {"seq", "job", "stdout_sha256"}
            or type(value["seq"]) is not int or not 0 < value["seq"] < 2**63
            or not all(isinstance(value[k], str) and re.fullmatch("[a-f0-9]{64}", value[k])
                       for k in ("job", "stdout_sha256"))):
        raise ValueError("invalid_arguments")
    return dict(value)


def _label(text: object) -> bool:
    return (isinstance(text, str) and 0 < len(text) <= LIMITS.comparison_label_bytes_max
            and text == text.strip() and re.fullmatch(r"[\w ./+%()\-]+", text) is not None
            and len(text.encode()) <= LIMITS.comparison_label_bytes_max)


def item(event: Mapping[str, Any], *, source: str | None = None) -> dict[str, Any] | None:
    """Keep the original command identity. An assistant's words never make a result card."""
    if event["kind"] not in KINDS or not event.get("turn"):
        return None
    actor = event.get("actor_ref")
    if actor is None:
        actor = {"kind": "agent", "id": event.get("actor")}
    if actor != {"kind": "agent", "id": "core"}:
        return None
    row = event["payload"]
    if not isinstance(row, dict) or not all(
        isinstance(row.get(k), str) and re.fullmatch("[a-f0-9]{64}", row[k]) for k in ("job", "stdout_sha256")
    ):
        return None
    if event["kind"] == REJECTED:
        code = row.get("code")
        if not isinstance(code, str) or code not in _ISSUES:
            return None
        label, text = _ISSUES[code]
        if code == "paired_sample_mismatch":
            if not _reference_before(row.get("sample_seq"), event.get("seq")) or not all(
                type(row.get(key)) is int and 2 <= row[key] <= LIMITS.comparison_pairs_max
                for key in ("observed", "expected")
            ):
                return None
            text += f" {row['observed']} observed · {row['expected']} expected. Estimate withheld."
        return {"seq": event["seq"], "turn": event["turn"], "recipient": "core", "role": "notice",
                "symbol": "exclamationmark.triangle", "label": label, "text": text}

    def number(value: object) -> bool:
        return (type(value) is int and value.bit_length() <= 1023) or (type(value) is float and math.isfinite(value))

    if (not all(_label(row.get(k)) for k in ("baseline", "candidate", "metric")) or row["baseline"] == row["candidate"]
            or not all(number(row.get(k)) for k in ("baseline_mean", "candidate_mean", "difference", "standard_error"))
            or row["standard_error"] < 0
            or not all(type(row.get(k)) is int and row[k] >= 0 for k in ("higher", "lower", "equal", "count"))
            or not 2 <= row["count"] <= LIMITS.comparison_pairs_max
            or row["count"] != row["higher"] + row["lower"] + row["equal"]):
        return None
    for name in ("lowest", "highest"):
        point = row.get(name)
        if (not isinstance(point, dict) or not _label(point.get("id"))
                or not all(number(point.get(k)) for k in ("baseline", "candidate", "difference"))):
            return None
    interval = row.get("paired_t_95")
    if interval is not None and not (
        isinstance(interval, list) and len(interval) == 2 and all(map(number, interval))
        and interval[0] <= row["difference"] <= interval[1]
    ):
        return None
    text = (f"{row['metric']} · {row['candidate']} − {row['baseline']} {row['difference']:+.5g}"
            f" · {row['count']} pairs")
    card = {k: row[k] for k in (
        "baseline", "candidate", "metric", "job", "stdout_sha256", "baseline_mean", "candidate_mean",
        "count", "higher", "equal", "lower", "difference", "standard_error", "lowest", "highest",
    )}
    card["paired_t_95"] = interval
    if "sample_seq" in row:
        if not _reference_before(row["sample_seq"], event.get("seq")):
            return None
        card["sample_seq"] = row["sample_seq"]
        text += " · IDs matched"
    if source:
        card["source"] = source
    return {"seq": event["seq"], "turn": event["turn"], "recipient": "core",
            "role": "activity", "text": text, "comparison": card}


def _reference_before(reference: object, sequence: object) -> bool:
    return type(reference) is int and type(sequence) is int and 0 < reference < sequence < 2**63


def _measured_pair(pair: Any, baseline: str, candidate: str) -> tuple[str, float, float] | None:
    if not isinstance(pair, list):
        return None
    if len(pair) == 2 and isinstance(pair[1], dict):
        key, values = pair
        arms = {baseline, candidate}
        extra = values.keys() - arms
        if not arms <= values.keys() or len(extra) > 1 or not extra <= {"diff", "difference", "delta"}:
            return None
        before, after = values[baseline], values[candidate]
        numbers = values.values()
    elif len(pair) == 3:
        key, before, after = pair
        numbers = (before, after)
    else:
        return None
    if type(key) is int and -(2**63) <= key < 2**64:
        key = str(key)
    if not isinstance(key, str) or not _label(key):
        return None
    try:
        if not all(type(n) in (int, float) and math.isfinite(n) for n in numbers):
            return None
    except OverflowError:
        return None
    a, b = float(before), float(after)
    return (key, a, b) if math.isfinite(b - a) else None


def _sample_points(raw: str, card: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    """Project only the numeric arms and the same short pair labels as Core."""
    def distinct(entries: list[tuple[str, Any]]) -> dict[str, Any]:
        record = dict(entries)
        if len(record) != len(entries):
            raise ValueError("duplicate_measurement")
        return record

    try:
        sample = json.loads(raw, object_pairs_hook=distinct)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(sample, dict) or sample.get("kind") != "paired"
            or any(sample.get(key) != card[key] for key in ("candidate", "baseline", "metric"))
            or not isinstance(pairs := sample.get("pairs"), list) or len(pairs) != card["count"]):
        return None
    observations: dict[str, tuple[float, float]] = {}
    points = []
    higher = lower = 0
    for pair in pairs:
        row = _measured_pair(pair, card["baseline"], card["candidate"])
        if row is None or row[0] in observations:
            return None
        key, a, b = row
        observations[key] = (a, b)
        higher += int(b > a)
        lower += int(b < a)
        points.append({"id": key, "baseline": a, "candidate": b, "difference": b - a})
    for field in ("best_case", "worst_case"):
        examples = sample.get(field, [])
        if not isinstance(examples, list) or len(examples) > min(LIMITS.comparison_examples_max, len(observations)):
            return None
        seen: set[str] = set()
        for example in examples:
            row = _measured_pair(example, card["baseline"], card["candidate"])
            if row is None or row[0] in seen or observations.get(row[0]) != row[1:]:
                return None
            seen.add(row[0])
    if higher != card["higher"] or lower != card["lower"]:
        return None
    return points


def _pooling_values(text: object) -> dict[str, Any] | None:
    """A short final answer may carry one data-only two-customer model."""
    tag = "\n\n```synth-pooling\n"
    if not isinstance(text, str) or tag not in text or len(text) > 4000 or text.count("```") != 2:
        return None
    words, _, tail = text.partition(tag)
    if not words.strip() or not tail.rstrip().endswith("\n```") or len(tail) > 256:
        return None

    def distinct(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate_field")
        return result

    try:
        raw = json.loads(tail.rstrip()[:-4], object_pairs_hook=distinct)
    except (ValueError, RecursionError):
        return None
    if not isinstance(raw, dict) or set(raw) - {"correlation", "weight", "claim", "citation"}:
        return None
    for key, lower in (("correlation", -100), ("weight", 0)):
        if type(raw.get(key)) is not int or not lower <= raw[key] <= 100:
            return None
    if "claim" in raw and raw["claim"] not in ("A1", "A2", "L1", "C1"):
        return None
    if "citation" in raw and (
        "claim" not in raw or not isinstance(raw["citation"], str)
        or not re.fullmatch(r"[0-9]{2}(?:0[1-9]|1[0-2])\.[0-9]{4,5}(?:v[1-9][0-9]{0,3})?", raw["citation"])
    ):
        return None
    return raw


def _same_message(data: Mapping[str, Any], text: str) -> bool:
    if "text" in data:
        return "text_ref" not in data and data["text"] == text
    reference = data.get("text_ref")
    if not isinstance(reference, Mapping) or type(reference.get("bytes")) is not int:
        return False
    try:
        encoded = text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return reference["bytes"] == len(encoded) and reference.get("sha256") == sha256(encoded).hexdigest()


def _input_operation(reservation: Mapping[str, Any]) -> str | None:
    cause = reservation.get("cause_ref")
    if not isinstance(cause, Mapping) or cause.get("kind") != "input":
        return None
    operation = cause.get("id")
    return operation if isinstance(operation, str) and re.fullmatch("[a-f0-9]{32}", operation) else None


def _final_reply(row: Mapping[str, Any], start: int, message: Mapping[str, Any], end: Mapping[str, Any]) -> bool:
    """Commentary, failed turns, clipped text and another reservation cannot settle a question."""
    data, result = message["payload"], end["payload"]
    outcome = result.get("outcome")
    if isinstance(outcome, Mapping):
        outcome = outcome.get("kind")
    message_id, ids = data.get("message_id"), result.get("message_ids")
    return (
        row.get("role") == "agent" and not row.get("streaming") and not row.get("live")
        and type(row.get("seq")) is int and row["seq"] == message["seq"]
        and start < message["seq"] < end["seq"]
        and type(message.get("cause")) is int and type(end.get("cause")) is int
        and message["cause"] == start == end["cause"]
        and outcome == "completed" and result.get("role") == "core"
        and isinstance(message_id, str) and bool(message_id) and isinstance(ids, list) and ids[-1:] == [message_id]
        and data.get("role") == "core" and data.get("actor") == "core"
        and isinstance(row.get("text"), str) and _same_message(data, row["text"])
    )


def bind_answers(rows: list[dict[str, Any]], journal: tuple[Mapping[str, Any], ...], run: str) -> None:
    """Join an owner's visible Core work, final replies and local models to a single journal."""
    visible: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        # The same cached message may appear in several snapshots with different history coverage.
        row.pop("reply_to_operation", None)
        row.pop("pooling_view", None)
        turn = row.get("turn")
        if (row.get("recipient") == "core" and isinstance(turn, str) and turn
                and (row.get("role") == "agent" or (row.get("role") == "activity" and row.get("live") is True))):
            visible.setdefault(turn, []).append(row)
    if not visible or not run:
        return

    starts: dict[str, Mapping[str, Any]] = {}
    finals: dict[str, Mapping[str, Any]] = {}
    ends: dict[str, Mapping[str, Any]] = {}
    ambiguous: set[str] = set()
    for event in journal:
        data, seq = event.get("payload"), event.get("seq")
        if event.get("run") != run or type(seq) is not int or seq <= 0 or not isinstance(data, Mapping):
            continue
        kind = event.get("kind")
        turn = event.get("turn") or (data.get("id") if kind == "turn.reserved" else None)
        if not isinstance(turn, str) or turn not in visible:
            continue
        if kind == "turn.reserved":
            if data.get("role") != "core" or (turn in starts and starts[turn] != event):
                ambiguous.add(turn)
            starts[turn] = event
        elif kind == "message.completed" and data.get("phase") == "final":
            if turn not in finals or seq > finals[turn]["seq"]:
                finals[turn] = event
        elif kind == "turn.finished":
            if turn in ends and ends[turn] != event:
                ambiguous.add(turn)
            ends[turn] = event

    for turn, start in starts.items():
        if turn in ambiguous:
            continue
        operation = _input_operation(start)
        end, final = ends.get(turn), finals.get(turn)
        for row in visible[turn]:
            if end is None:
                if operation and row.get("role") == "activity" and row.get("live") is True:
                    row["reply_to_operation"] = operation
            elif final is not None and _final_reply(row, start["seq"], final, end):
                if operation:
                    row["reply_to_operation"] = operation
                if (values := _pooling_values(row["text"])) is not None:
                    row["pooling_view"] = values


def read_pairs(client: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    """Read one retained sample through the owner's existing redacted command-log operation."""
    if client.viewer is not None:
        raise ValueError("desktop_owner_required")
    if "epoch" not in args:
        raise ValueError("invalid_arguments")
    ref = sample_reference({k: v for k, v in args.items() if k != "epoch"})
    seq = ref["seq"]
    event = client.event(seq)
    row = item(event)
    if row is None or "comparison" not in row or event.get("run") != client.run or row["seq"] != seq:
        raise ValueError("comparison_changed")
    card = row["comparison"]
    identity = {key: card[key] for key in ("job", "stdout_sha256")}
    if any(args[key] != value for key, value in identity.items()):
        raise ValueError("comparison_changed")

    # A comparison must fit in a single complete log page.
    # Never fall back to a path, a different run, a partial page or model-authored prose.
    page = client.send("command_log", job=card["job"], stream="stdout", offset=0)
    text = page.get("text")
    if not isinstance(text, str) or not 0 < len(text) <= LIMITS.comparison_bytes_max:
        return identity | {"state": "unavailable"}
    data = text.encode()
    if (page.get("job") != card["job"] or page.get("stream") != "stdout" or page.get("offset") != 0
            or page.get("next_offset") is not None or page.get("bytes") != len(data)
            or len(data) > LIMITS.comparison_bytes_max
            or sha256(data).hexdigest() != card["stdout_sha256"]):
        return identity | {"state": "mismatch"}
    points = _sample_points(text, card)
    if points is None:
        return identity | {"state": "mismatch"}
    return identity | {"state": "available", "points": points}


def describe(card: Mapping[str, Any], headline: str) -> str:
    lines = [headline, f"{card['baseline']} {card['baseline_mean']:.5g} · {card['candidate']} {card['candidate_mean']:.5g}"]
    if "sample_seq" in card:
        lines.append(f"Pair IDs matched comparison {card['sample_seq']}")
    if interval := card["paired_t_95"]:
        lines.append(f"95% paired t interval {interval[0]:.5g} to {interval[1]:.5g}")
    else:
        constant = card["standard_error"] == 0 and card["lowest"]["difference"] == card["highest"]["difference"]
        lines.append("No variation across pairs" if constant else "Interval unavailable")
    lines.append(f"{card['higher']} higher · {card['equal']} tied · {card['lower']} lower")
    for name in ("lowest", "highest"):
        point = card[name]
        lines.append(f"{name.title()} · {point['id']} · {card['candidate']} {point['candidate']:.5g} "
                     f"− {card['baseline']} {point['baseline']:.5g} = {point['difference']:+.5g}")
    lines.extend([f"Command `{card['job']}`", f"Stdout SHA-256 `{card['stdout_sha256']}`"])
    return "\n".join(lines)
