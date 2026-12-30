"""Resolve the selected observation on the host. Never trust a number from the renderer."""

from __future__ import annotations

import json
import re
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from .limits_python import LIMITS as PY_LIMITS
from .notebook_cell_outputs import read_output
from .notebook_evidence import EvidenceStatus, EvidenceStore
from .notebook_experiment_compare import compare_runs
from .notebook_policy_run import DispatchJournal
from .notebook_project import NotebookProject
from .notebook_question_records import encode
from .notebook_question_timeline import report_events

__all__ = ["Observation", "resolve", "threshold"]


@dataclass(frozen=True)
class Observation:
    summary: str
    source_revision: str
    run_id: str
    attempt_id: str
    details: tuple[str, ...]
    value: str | None = None
    unit: str = ""
    source_block_id: str = ""
    evidence_revision: str = ""
    stale: bool = False
    trace: tuple[dict, ...] = ()
    measured_delta: str | None = None
    file_target: str = ""
    file_digest: str = ""


def _trace(project: NotebookProject, owner: Path, runs: list[dict]) -> tuple[dict, ...]:
    from . import notebook_experiment as experiment

    events = []
    with closing(experiment._connect(owner)) as db:
        for run in runs:
            row = db.execute(
                """SELECT dispatched_ms, received_ms FROM run_observations
                   WHERE project=? AND action=? AND execution_digest=?""",
                (project.read().project_id, run["action_id"], run["execution_digest"]),
            ).fetchone()
            if row is None or row["received_ms"] < row["dispatched_ms"]:
                continue
            events.append({"at": row["dispatched_ms"], "label": "Dispatched", "details": [run["action_id"]]})
            events.append(
                {"at": row["received_ms"], "label": "Report received", "details": [run["action_id"], run["status"]]}
            )
    for event in events:
        event["run_id"] = event["details"][0]
    return tuple(sorted(events, key=lambda event: event["at"]))


def threshold(value: object) -> str:
    if not isinstance(value, str) or (value and not re.fullmatch(r"-?(?:0|[1-9][0-9]{0,15})(?:\.[0-9]{1,12})?", value)):
        raise ValueError("invalid_question_minimum")
    return value


def _pin(project: NotebookProject, source: dict) -> Observation:
    if source.keys() != {"kind", "evidence_revision"}:
        raise ValueError("invalid_question_pin")
    store = EvidenceStore(project)
    pin = next((p for p in store.pins() if p.revision == source["evidence_revision"]), None)
    if pin is None or pin.withdrawn:
        raise ValueError("question_evidence_unavailable")
    status = store.status(pin)
    if status in {EvidenceStatus.MISSING, EvidenceStatus.WITHDRAWN}:
        raise ValueError("question_evidence_unavailable")
    details = [f"Evidence · {pin.relation}", f"Recorded by {pin.author}", pin.method]
    summary = pin.outcome
    if pin.comparison_decision:
        details.append("Decision · " + pin.decision)
    if pin.comparison_decision and pin.method == "multi-run comparison":
        receipt = store.reopen(pin.revision)
        if receipt is not None:
            facts = json.loads(receipt)
            if not isinstance(facts, dict) or facts.get("schema") != "synth.multi-run-comparison.v1":
                raise ValueError("question_receipt_changed")
            result = facts["summary"]
            count = f"{result['comparable_trials']} of {result['total_trials']} pairs comparable"
            summary = f"{count} · {pin.decision} · {pin.outcome}"
            for row in facts["filtered_trials"][:PY_LIMITS.question_source_trials]:
                details.append(f"{row['trial_id']} · {_score_line(row)}")
    if len(summary.encode()) > 4096:
        raise ValueError("question_excerpt_too_large")
    return Observation(
        summary,
        pin.source_digest,
        pin.run_id,
        pin.trial_id,
        tuple(details),
        source_block_id=pin.block_id,
        evidence_revision=pin.revision,
        stale=status not in {EvidenceStatus.CURRENT, EvidenceStatus.UNPINNED},
        trace=(
            {
                "at": int(datetime.fromisoformat(pin.created_at).timestamp() * 1000),
                "label": "Evidence recorded",
                "details": [summary],
            },
        ),
    )


def _score_line(row: dict) -> str:
    def side(which: str) -> str:
        number = row[which + "_score"]
        return str(number) if number is not None else f"{row[which + '_status']} · no score"

    delta = row["delta"]
    change = "no paired change" if delta is None else "Δ " + str(delta)
    return f"{side('baseline')} → {side('candidate')} · {change}"


def _comparison(project: NotebookProject, owner: Path, source: dict, *, live: bool) -> Observation:
    if source.keys() - {"metric"} != {"kind", "query", "trial_id", "comparison_digest"}:
        raise ValueError("invalid_question_trial")
    if source.get("metric", "delta") not in ("delta", "per_hour"):
        raise ValueError("invalid_question_trial")
    query = source["query"]
    trial = source["trial_id"]
    accepted = {
        "action_ids",
        "source_path",
        "source_paths",
        "candidate_action_id",
        "only_regressions",
        "only_improvements",
        "only_ties",
        "min_abs_delta",
        "selected_trial_ids",
    }
    if (
        not isinstance(query, dict)
        or set(query) - accepted
        or not isinstance(trial, str)
        or not trial.strip()
        or len(trial) > 256
        or len(encode(query).encode()) > 16384
        or query.get("selected_trial_ids", [trial]) != [trial]
        or any(
            key in query
            and (not isinstance(query[key], list) or not all(isinstance(name, str) and name for name in query[key]))
            for key in ("source_paths", "action_ids")
        )
        or any(key in query and not isinstance(query[key], str) for key in ("source_path", "candidate_action_id"))
    ):
        raise ValueError("invalid_question_trial")
    if live:
        query = {
            k: v for k, v in query.items() if k in {"action_ids", "source_path", "source_paths", "candidate_action_id"}
        }
    compared = compare_runs(project, owner, {**query, "selected_trial_ids": [trial]})
    if not live and compared["comparison_digest"] != source["comparison_digest"]:
        raise ValueError("question_comparison_changed")
    selected = compared["filtered_trials"]
    if len(selected) != 1 or selected[0]["trial_id"] != trial:
        raise ValueError("question_trial_unavailable")
    row = selected[0]
    summary = compared["summary"]
    run_id = compared["candidate_action_id"]
    details = [
        f"Baseline · {compared['baseline_action_id']}",
        f"Candidate · {run_id}",
        f"{summary['comparable_trials']} of {summary['total_trials']} pairs comparable",
    ]
    if summary.get("refusal"):
        details.append("Aggregate unavailable · " + summary["refusal"]["code"])
    pair = [run for run in compared["runs"] if run["action_id"] in {compared["baseline_action_id"], run_id}]
    for run in pair:
        for name in ("execution_digest", "inputs_digest", "output_digest"):
            if run.get(name):
                details.append(f"{run['action_id']} · {name} · {run[name]}")
    score = f"{trial} · {_score_line(row)}"
    if compared["mode"] == "journal_runs":
        trace = _trace(project, owner, pair)
        if len(trace) == 4:
            trace[-1]["details"].append(score)
    else:
        trace = report_events(EvidenceStore(project), compared, trial, score)
    if not trace:
        details.append("Dispatch and receipt times unrecorded")
    value = None if row["delta"] is None else str(row["delta"])
    if value is not None and not Decimal(value).is_finite():
        raise ValueError("invalid_question_value")
    measured_delta = value
    unit = "score delta"
    if source.get("metric") == "per_hour":
        unit = "score delta per run hour"
        seconds = next(r["elapsed_seconds"] for r in pair if r["action_id"] == run_id)
        if not seconds or seconds <= 0:
            if not live:
                raise ValueError("Recorded run duration required")
            value = None
            details.append("Run duration unavailable")
        elif value is not None:
            rate = Decimal(value) * 3600 / Decimal(str(seconds))
            details.append(f"{value} × 3600 ÷ {seconds} s · {unit}")
            value = str(rate.normalize())
    return Observation(
        score,
        compared["comparison_digest"],
        # In a multi-file comparison the local candidate identifier is a private file path.
        "candidate-" + pair[-1]["output_digest"] if compared["mode"] == "saved_results" else run_id,
        trial,
        tuple(details),
        value=value,
        unit=unit,
        measured_delta=measured_delta,
        file_target=query.get("source_path", ""),
        file_digest=compared.get("source_digest", ""),
        stale=any(not r["current"] for r in compared["runs"]),
        trace=trace,
    )


def _file(project: NotebookProject, owner: Path, source: dict) -> Observation:
    from . import notebook_experiment as experiment
    from .notebook_experiment_outputs import _finished_run, _output

    if source.keys() != {"kind", "action_id", "output_name", "sha256"}:
        raise ValueError("invalid_question_output")
    journal = DispatchJournal(owner, project_root=project.root)
    run = _finished_run(journal, project.read().project_id, experiment._action(source["action_id"]))
    output = _output(run, source["output_name"])
    if output.sha256 != source["sha256"]:
        raise ValueError("question_output_changed")
    read_output(owner, output)
    with closing(experiment._connect(owner)) as connection:
        report = experiment._report(project, connection, run)
    request = report["request"]
    details = [f"Run · {run.action_id}", "Output · " + output.sha256, "Execution · " + request["execution_digest"]]
    details.extend(f"Input · {pin['sha256']}" for pin in request["inputs"])
    return Observation(
        f"{output.name} · {output.size} bytes",
        output.sha256,
        run.action_id,
        output.name,
        tuple(details),
        stale=report["stale"],
        trace=_trace(
            project,
            owner,
            [{"action_id": run.action_id, "execution_digest": request["execution_digest"], "status": report["status"]}],
        ),
    )


def resolve(project: NotebookProject, owner: Path, source: dict, *, live: bool) -> Observation:
    if not isinstance(source, dict) or not source:
        raise ValueError("invalid_question_source")
    match source.get("kind"):
        case "pin":
            return _pin(project, source)
        case "comparison":
            return _comparison(project, owner, source, live=live)
        case "output":
            return _file(project, owner, source)
        case _:
            raise ValueError("invalid_question_source")
