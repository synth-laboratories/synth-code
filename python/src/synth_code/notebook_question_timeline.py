"""A saved comparison can carry bounded, dated observations from the same investigation."""

from __future__ import annotations

import hashlib
import json
import re

from .notebook_evidence import EvidenceStore

_LABELS = {
    "queued": "Queued",
    "started": "Started",
    "heartbeat": "Last contact",
    "reported": "Report received",
    "failed_no_score": "Failed · no score",
    "outcome_unknown": "Outcome unknown · no score",
}


def report_events(store: EvidenceStore, comparison: dict, trial: str, summary: str) -> tuple[dict, ...]:
    """Only the selected row can supply a score. A heartbeat is never a completion."""
    if comparison["mode"] != "saved_artifact":
        return ()
    data = store._source(comparison["runs"][0]["code_path"])
    if hashlib.sha256(data).hexdigest() != comparison["source_digest"]:
        raise ValueError("question_comparison_changed")
    saved = json.loads(data)
    events = saved.get("report_events", [])
    if not isinstance(events, list) or len(events) > 128:
        raise ValueError("invalid_report_events")
    previous = 0
    result = []
    last_contact = {}
    seen_report = False
    for raw in events:
        if not isinstance(raw, dict) or not raw:
            raise ValueError("invalid_report_event")
        at, run, state = raw.get("at_ms"), raw.get("run_id"), raw.get("status")
        if (
            type(at) is not int
            or not previous <= at <= 253402300799999
            or not isinstance(run, str)
            or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", run)
            or not isinstance(state, str)
            or state not in _LABELS
        ):
            raise ValueError("invalid_report_event")
        previous = at
        fields = {"at_ms", "run_id", "status"}
        details = [run]
        if state == "reported":
            fields.add("trial_id")
            if not isinstance(raw.get("trial_id"), str) or raw.keys() != fields:
                raise ValueError("invalid_report_trial")
            if raw["trial_id"] != trial or saved.get("run_id") != run:
                continue
            if seen_report:
                raise ValueError("ambiguous_report_time")
            seen_report = True
            details.append(summary)
        if state == "failed_no_score" and ("processed" in raw or "scheduled" in raw):
            fields.update(("processed", "scheduled"))
            done, total = raw.get("processed"), raw.get("scheduled")
            if type(total) is not int or type(done) is not int or not 0 <= done <= total <= 10**12:
                raise ValueError("invalid_report_progress")
            details.append(f"{done} of {total} examples")
        if raw.keys() != fields:
            raise ValueError("invalid_report_fields")
        event = {"at": at, "run_id": run, "label": _LABELS[state], "details": details}
        if state == "heartbeat":
            last_contact[run] = at
        if state == "outcome_unknown" and run in last_contact:
            event["last_contact_ms"] = last_contact[run]
        result.append(event)
    return tuple(result)
