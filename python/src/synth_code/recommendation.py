"""Revision-bound experiment recommendations from committed public pair evidence."""

from __future__ import annotations

import hashlib
import json
import math
import re

from .client import Client
from .history import events, paired_grade_events
from .limits import LIMITS
from .session import latest, revise

__all__ = [
    "choose_experiment",
    "current_preference",
    "recommend_next",
    "recommendation_lines",
    "set_preference",
]

PREFERENCE = "experiment-evidence-order"
PREFERENCE_KIND = "pressure.correction"
DECISION_KIND = "pressure.decision"
DECISION_PREFIX = "next-experiment-"
INSTRUCTIONS = {
    "default": "Use the default evidence order. Lead with the largest absolute paired score changes.",
    "regressions-first": (
        "Lead experiment recommendations with losing seeds. Show the most negative "
        "paired deltas first, and cite this active preference revision."
    ),
}


def set_preference(
    client: Client,
    mode: str,
    *,
    operation: str,
    expected: int | None = None,
    cause: int = 1,
    note: str | None = None,
) -> dict:
    """Record, supersede, or clear this investigation's evidence-order correction."""
    _validate_run(client)
    if mode == "losing-seeds-first":
        mode = "regressions-first"
    if mode not in INSTRUCTIONS:
        raise ValueError("Choose regressions-first or default")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", operation):
        raise ValueError("Invalid preference operation ID")
    if note is not None and (not note.strip() or len(note.encode()) > 500):
        raise ValueError("Use a preference note of 1–500 UTF-8 bytes")
    correction = {"mode": mode, "instruction": INSTRUCTIONS[mode], "note": note}
    text = _canonical(correction | {"operation": operation})
    if expected is None:
        expected = 0
        # Recover the original compare-and-set revision if this operation already committed.
        for event in _preference_history(client):
            data = event["payload"]
            expected = data["revision"]
            if json.loads(data["summary"])["operation"] == operation:
                expected -= 1
                break
    receipt = revise(
        client, PREFERENCE_KIND, client.run, PREFERENCE, expected, text, operation, cause
    )
    return receipt | correction


def current_preference(client: Client) -> dict:
    """Return the active correction and the durable event that established it."""
    _validate_run(client)
    preference = {
        "scope": client.run,
        "document": PREFERENCE,
        "revision": 0,
        "event": None,
        "mode": "default",
        "note": None,
    }
    for event in _preference_history(client):
        data = event["payload"]
        correction = json.loads(data["summary"])
        mode = correction["mode"]
        if mode not in INSTRUCTIONS:
            raise ValueError("Invalid experiment evidence-order correction")
        preference.update(
            revision=data["revision"], event=event["seq"], mode=mode, note=correction.get("note")
        )
    return preference


def recommend_next(client: Client, turn_id: str) -> dict:
    """Rank a turn's committed public pairs and suggest one bounded next experiment."""
    pairs = [_evidence(event) for event in paired_grade_events(client, turn_id)]
    if not pairs:
        raise ValueError(f"No committed paired grades for turn {turn_id!r}")
    if len({row["seed"] for row in pairs}) != len(pairs):
        raise ValueError(f"Multiple paired grades match a seed for turn {turn_id!r}")
    if len({row["metric"] for row in pairs}) != 1:
        raise ValueError(f"Paired grades use different metrics for turn {turn_id!r}")
    preference = current_preference(client)
    regressions_first = preference["mode"] == "regressions-first"
    ranked = sorted(pairs, key=lambda row: _rank(row, regressions_first))
    experiment = _next_experiment(ranked[0])
    review = {
        "run": client.run,
        "turn": turn_id,
        "preference": preference,
        "evidence": ranked,
        "next_experiment": experiment,
    }
    choice, results = _selection_and_results(client, turn_id)
    return review | {
        "basis": hashlib.sha256(_canonical(review).encode()).hexdigest(),
        "summary": (
            f"{_describe(ranked[0])} {experiment['action']} {_preference_citation(preference)}"
        ),
        "choice": choice,
        "results": results,
    }


def recommendation_lines(report: dict) -> list[str]:
    """Present the leading evidence, action, active correction and any recorded choice."""
    lines = [_describe(row) for row in report["evidence"][: LIMITS.recommendation_evidence_rows]]
    remaining = len(report["evidence"]) - len(lines)
    if remaining:
        lines.append(f"{remaining} more paired seeds.")
    lines.extend(
        (
            report["next_experiment"]["action"],
            _preference_citation(report["preference"]),
        )
    )
    choice = report["choice"]
    if choice is not None:
        lines.append(
            f"Chosen seed {choice['seed']} (event {choice['event']}). {choice['reason']}"
        )
    for result in report.get("results", []):
        experiment = result["experiment"]
        value = experiment["value"]
        measured = "" if value is None else f" · {experiment['metric']} {value:g}"
        lines.append(f"Result #{result['event']} · {experiment['outcome']}{measured}")
        lines.append(experiment["conditions"])
        if experiment["artifact_sha256"]:
            lines.append(f"Evidence SHA-256 {experiment['artifact_sha256']}")
    return lines


def choose_experiment(
    client: Client,
    turn_id: str,
    seed: int,
    reason: str,
    *,
    operation: str,
    expected_basis: str | None = None,
) -> dict:
    """Commit the owner's selected seed with its evidence and preference provenance."""
    _validate_run(client)
    if type(seed) is not int or seed < 0:
        raise ValueError("Use a nonnegative integer seed")
    reason = reason.strip()
    if not reason or len(reason.encode()) > 1000:
        raise ValueError("Use a reason of 1–1000 UTF-8 bytes")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", operation):
        raise ValueError("Invalid experiment selection operation ID")
    document = DECISION_PREFIX + hashlib.sha256(operation.encode()).hexdigest()
    previous = latest(client, client.run, document)
    if previous is not None:
        choice = json.loads(previous["text"])
        if (choice["turn"], choice["seed"], choice["reason"]) != (turn_id, seed, reason):
            raise ValueError("Experiment selection operation already has different input")
        if choice["expected_basis"] != expected_basis:
            raise ValueError("Experiment selection operation already has a different basis")
        return _selection_result(choice, previous["event"], previous["revision"], document)
    review = recommend_next(client, turn_id)
    if expected_basis is not None and expected_basis != review["basis"]:
        raise ValueError(
            "Experiment evidence or preference changed. Review the recommendation again."
        )
    selected = next((row for row in review["evidence"] if row["seed"] == seed), None)
    if selected is None:
        raise ValueError(f"Seed {seed} has no paired evidence for turn {turn_id!r}")
    # The runtime sends a bounded document preview to the next agent turn.
    # Keep the operator's reason and selected seed ahead of the provenance hashes.
    choice = {"seed": seed, "reason": reason, **_next_experiment(selected)} | {
        "turn": turn_id,
        "evidence": selected,
        "preference": review["preference"],
        "basis": review["basis"],
        "expected_basis": expected_basis,
    }
    receipt = revise(
        client,
        DECISION_KIND,
        client.run,
        document,
        0,
        json.dumps(choice, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
        operation,
        selected["event"],
    )
    return _selection_result(choice, receipt["seq"], receipt["revision"], document)


def _selection_result(choice: dict, event: int, revision: int, document: str) -> dict:
    result = {key: value for key, value in choice.items() if key != "expected_basis"}
    return result | {"event": event, "revision": revision, "document": document}


def _selection_and_results(
    client: Client, turn_id: str
) -> tuple[dict | None, list[dict]]:
    selected = None
    results = {}
    for event in events(client):
        data = event["payload"]
        if data.get("scope") != client.run:
            continue
        document = data.get("document", "")
        if event["kind"] == "experiment.trial":
            # A revision can correct a result or move it to another decision.
            results.pop(document, None)
            experiment = data.get("experiment")
            if (
                selected
                and event["cause"] == selected["event"]
                and experiment
                and selected["event"] in experiment["source_events"]
            ):
                results[document] = {
                    "event": event["seq"],
                    "document": document,
                    "revision": data["revision"],
                    "experiment": experiment,
                }
            continue
        if event["kind"] != DECISION_KIND or not document.startswith(DECISION_PREFIX):
            continue
        choice = json.loads(data["summary"])
        if choice["turn"] == turn_id:
            selected = _selection_result(
                choice, event["seq"], data["revision"], document
            )
            results.clear()
    return selected, list(results.values())


def _preference_citation(preference: dict) -> str:
    revision = preference["revision"]
    if not revision:
        return "Evidence order follows the investigation default."
    return (
        f"Evidence order follows {preference['mode']}, "
        f"preference revision {revision} (event {preference['event']})."
    )


def _preference_history(client: Client):
    for event in events(client):
        if event["kind"] != PREFERENCE_KIND:
            continue
        data = event["payload"]
        if data.get("scope") == client.run and data.get("document") == PREFERENCE:
            yield event


def _validate_run(client: Client) -> None:
    if client.run == "workspace":
        raise ValueError("Experiment preferences require a named investigation")


def _canonical(body: dict) -> str:
    return json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _evidence(event: dict) -> dict:
    pair = event["payload"]["pair"]
    baseline, candidate = pair["baseline"], pair["candidate"]
    delta = None
    if pair["disposition"] == "scored" and baseline is not None and candidate is not None:
        change = candidate - baseline
        if math.isfinite(change):
            delta = change
    return pair | {"event": event["seq"], "delta": delta}


def _rank(row: dict, regressions_first: bool) -> tuple:
    delta = row["delta"]
    if delta is None:
        return (2, 0, row["seed"], row["event"])
    if regressions_first and delta < 0:
        return (0, delta, row["seed"], row["event"])
    return (1, -abs(delta), row["seed"], row["event"])


def _next_experiment(row: dict) -> dict:
    seed = row["seed"]
    delta = row["delta"]
    if delta is None:
        action = f"Restore comparable measurements on public seed {seed}."
    elif delta < 0:
        action = f"Replay public seed {seed} against both policies and inspect their first divergent decision."
    elif delta > 0:
        action = f"Replicate the gain from public seed {seed} on another matched public seed."
    else:
        action = f"Repeat public seed {seed} against both policies to check the tie."
    return {"seed": seed, "action": action, "grade_event": row["event"]}


def _describe(row: dict) -> str:
    seed, delta = row["seed"], row["delta"]
    if delta is None:
        return f"Seed {seed} has no comparable paired score (event {row['event']})."
    return (
        f"Seed {seed} moved from {row['baseline']:g} to {row['candidate']:g} "
        f"({delta:+g} {row['metric']}, event {row['event']})."
    )
