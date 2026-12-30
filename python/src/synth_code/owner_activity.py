"""Fold native owner-control receipts into the activity shown by both clients."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace

from .cells import sanitize_text
from .job_tray import JobRow, job_title, readable_operation

_MONITOR = {
    ("bind", "active"): "Linked to stream",
    ("pause", "paused"): "Paused",
    ("resume", "active"): "Resumed",
    ("remove", "removed"): "Removed",
}
_MONITOR_ID = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")
_FAILED = frozenset({"failed", "timed_out", "launch_failed"})
_TERMINAL = _FAILED | {"succeeded", "stopped"}
_JOB_ID = re.compile(r"[0-9a-f]{64}")
_DAG_OPERATION = re.compile(r"temper-dag-([0-9a-f]{8})[0-9a-f]{40}")


@dataclass(frozen=True, slots=True)
class OwnerActivity:
    header: str
    text: str
    sequence: int
    detail: str
    error: bool = False
    replace_sequence: int | None = None


@dataclass(frozen=True, slots=True)
class _JobActivity:
    state: str
    activity: OwnerActivity
    settled: bool
    has_source: bool


def _details(event: Mapping, **fields) -> str:
    fields = {"Journal event": event["seq"], "Time": event.get("at"), **fields}
    return "\n".join(
        f"{label} · {sanitize_text(str(value))}" for label, value in fields.items()
        if isinstance(value, (str, int)) and value != ""
    )


def _operation(value: object) -> str:
    if not isinstance(value, str):
        return ""
    if _DAG_OPERATION.fullmatch(value) or _JOB_ID.fullmatch(value):
        return value
    from .redact import redact

    return sanitize_text(redact(value)[0]).strip()


def _monitor_name(data: Mapping) -> str:
    """Human name of the automation a monitor control refers to."""
    binding = data.get("binding") if isinstance(data.get("binding"), Mapping) else {}
    for value in (data.get("label"), binding.get("label")):
        if isinstance(value, str) and (name := sanitize_text(value).strip()):
            return name
    monitor = data.get("monitor_id") or binding.get("monitor_id")
    if isinstance(monitor, str) and _MONITOR_ID.fullmatch(monitor):
        words = re.sub(r"[-_]+", " ", monitor)
        return words[:1].upper() + words[1:]
    return ""


def _node(data: Mapping) -> tuple[str | None, int | None]:
    """The workflow node a job event names (`{"node_id": "east", "attempt": 1}`), if any."""
    node = data.get("node")
    if not isinstance(node, Mapping):
        return None, None
    node_id, attempt = node.get("node_id"), node.get("attempt")
    name = sanitize_text(node_id).strip() if isinstance(node_id, str) else ""
    return (name or None), (attempt if type(attempt) is int else None)


def _job_heading(operation: str, node_id: str | None = None, attempt: int | None = None) -> tuple[str, str]:
    """`("Workflow job", "east")`: a workflow job by its node; a hash prefix only with no node."""
    workflow = _DAG_OPERATION.fullmatch(operation)
    if node_id:
        return ("Workflow job" if workflow else "Job"), job_title(operation, "", node_id, attempt)
    if workflow:
        return "Workflow job", workflow[1]
    return "Job", "Background job" if not operation or _JOB_ID.fullmatch(operation) else readable_operation(operation)


def _exit_reason(state: str, exit_code: object) -> str:
    """`exit code 3` on a failed job that reported one; nothing for a clean exit."""
    if state in _FAILED and type(exit_code) is int and exit_code != 0:
        return f"exit code {exit_code}"
    return ""


_STOP_REFUSED = {"already_finished": "already finished", "replaced": "was replaced"}


def _project_file_refused(event: Mapping, data: Mapping, sequence: int) -> OwnerActivity | None:
    from .project_file import ProjectFileRefusal

    file, code = data.get("file"), data.get("code")
    if not isinstance(file, str) or code not in set(ProjectFileRefusal):
        return None
    detail = _details(event, File=file, Reason=code)
    name = sanitize_text(file).strip()
    heading = "Shared memory" if code == ProjectFileRefusal.ORIGIN_UNREADABLE else "Project file"
    return OwnerActivity(heading, f"{name} not read · {ProjectFileRefusal(code).words}", sequence, detail)


class OwnerActivityProjection:
    def __init__(self) -> None:
        self._jobs: dict[str, _JobActivity] = {}
        # Job ids seen per shown name, oldest first: a later job of the same name is told apart.
        self._named: dict[str, list[str]] = {}
        # Job id and operation id -> the name its row shows, for prose that quotes the ids.
        self._names: dict[str, str] = {}
        # Per job: the settled exit code, and the last jobs-source row with its heading, so the
        # one lasting row keeps `exit code N` whichever of the two facts arrives last (qib7).
        self._exit_codes: dict[str, int] = {}
        self._source_rows: dict[str, tuple[str, JobRow]] = {}
        # Settled workflow nodes in journal order, and the one lasting `Workflow` row that names
        # them all: the last screen of a failed workflow still shows the failure (qib35).
        self._workflow: dict[str, str] = {}
        self._workflow_row: OwnerActivity | None = None

    @property
    def job_names(self) -> Mapping[str, str]:
        return self._names

    def _distinct(self, label: str, job: str) -> str:
        """`export` for the first job of that name, `export · 2` for the next (qfu27 D3)."""
        seen = self._named.setdefault(label, [])
        if job not in seen:
            seen.append(job)
        index = seen.index(job)
        return label if index == 0 else f"{label} · {index + 1}"

    def observe(self, event: Mapping, source_job: JobRow | None = None) -> OwnerActivity | None:
        kind, data, sequence = event["kind"], event["payload"], event["seq"]
        if isinstance(kind, str) and kind.startswith("memory."):
            from .memory_labels import MEMORY_CHANGE_KINDS, memory_change_text

            if kind in MEMORY_CHANGE_KINDS:
                # A `/memory` change is history: one lasting row per fact, the same in every client
                # and on reattach. The revision and ids stay in the details.
                text = memory_change_text(kind, data) if isinstance(data, Mapping) else None
                if text is None:
                    return None
                detail = _details(event, Revision=data.get("revision"), Project=data.get("project_id"),
                                  Entry=data.get("entry_id"))
                return OwnerActivity("Memory", text, sequence, detail)
        if kind == "project_file.refused":
            return _project_file_refused(event, data, sequence)
        if kind == "monitor.control":
            action, phase = data.get("action"), data.get("phase")
            if isinstance(action, str) and isinstance(phase, str) and (label := _MONITOR.get((action, phase))):
                detail = _details(event, Action=action, Phase=phase, **{"Cause event": event.get("cause")})
                name = _monitor_name(data)
                return OwnerActivity("Monitor", f"{name} · {label}" if name else label, sequence, detail)
            return None
        if kind == "job.stop.refused":
            return self._stop_refused(event, data, sequence)
        if kind in {"job.failed", "job.launch.settled"}:
            job, state = data.get("job"), data.get("state")
            if not isinstance(job, str) or not _JOB_ID.fullmatch(job) or not isinstance(state, str):
                return None
            if state not in ({"failed"} if kind == "job.failed" else _TERMINAL - {"failed"}):
                return None
            operation = _operation(data.get("operation"))
            node_id, attempt = _node(data)
            header, label = _job_heading(operation, node_id, attempt)
            label = self._distinct(label, job)
            self._name(label, job, operation)
            reason = _exit_reason(state, data.get("exit_code"))
            if type(code := data.get("exit_code")) is int and len(self._exit_codes) < 512:
                self._exit_codes[job] = code
            text = " · ".join(part for part in (label, state.replace("_", " "), reason) if part)
            if (source := self._source_rows.get(job)) is not None and source[1].state == state:
                # The jobs source already painted this job's row: keep its wording, add the code.
                header, row = source
                text = replace(row, exit_code=self._exit_codes.get(job)).notice
            detail = _details(event, Job=job, Operation=operation, Node=node_id or "", State=state, **{
                "Launch event": data.get("launch_seq"), "Exit code": data.get("exit_code"),
            })
            notice = OwnerActivity(header, text, sequence, detail, state in _FAILED)
            remembered = self._remember(job, _JobActivity(state, notice, settled=True, has_source=False))
            if header != "Workflow job" or remembered is None:
                return remembered
            return self._workflow_tally(job, label, state, reason, remembered)
        if kind == "source.fact" and data.get("plugin") == "jobs" and source_job is not None:
            operation = _operation(source_job.operation)
            header, label = _job_heading(operation, source_job.node_id, source_job.attempt)
            distinct = self._distinct(label, source_job.identity)
            self._name(distinct, source_job.identity, operation)
            if header == "Workflow job" and source_job.identity in self._workflow:
                return None  # The node is already named in the lasting `Workflow` row.
            projected = (
                replace(source_job, operation=distinct, node_id=None, attempt=None)
                if header == "Workflow job" or distinct != label else source_job
            )
            if len(self._source_rows) < 512 or source_job.identity in self._source_rows:
                self._source_rows[source_job.identity] = header, projected
            projected = replace(projected, exit_code=self._exit_codes.get(source_job.identity, projected.exit_code))
            notice = OwnerActivity(
                header, projected.notice, sequence,
                _details(event, Job=source_job.identity, Operation=operation), source_job.state in _FAILED,
            )
            return self._remember(
                source_job.identity, _JobActivity(source_job.state, notice, settled=False, has_source=True),
            )
        return None

    def _workflow_tally(self, job: str, label: str, state: str, reason: str,
                        node_row: OwnerActivity) -> OwnerActivity:
        """`Workflow · east ✗ exit code 3 · terms ✓ · west ✓`: one row, moved to the end as each node settles."""
        glyph = "✓" if state == "succeeded" else "✗" if state in _FAILED else state.replace("_", " ")
        if job in self._workflow or len(self._workflow) < 64:
            self._workflow[job] = " ".join(part for part in (label, glyph, reason) if part)
        previous = self._workflow_row
        replaced = previous.sequence if previous is not None else node_row.replace_sequence
        detail = "\n".join(part for part in (previous.detail if previous else "", node_row.detail) if part)
        failed = any("✗" in part for part in self._workflow.values())
        row = OwnerActivity("Workflow", " · ".join(self._workflow.values()), node_row.sequence, detail,
                            failed, replaced)
        self._workflow_row = row
        return row

    def _name(self, label: str, *ids: str) -> None:
        for identity in ids:
            if identity and len(self._names) < 512:
                self._names[identity] = label

    def _stop_refused(self, event: Mapping, data: Mapping, sequence: int) -> OwnerActivity | None:
        """`Stop ignored · export already finished` (06B): a Stop that reached a settled job."""
        job, reason = data.get("job"), data.get("reason")
        if not isinstance(job, str) or reason not in _STOP_REFUSED:
            return None
        _, label = _job_heading(_operation(data.get("operation")), *_node(data))
        name = self._distinct(label, job)
        detail = _details(event, Job=job, Reason=reason, Request=data.get("request_id"))
        return OwnerActivity("Job", f"Stop ignored · {name} {_STOP_REFUSED[reason]}", sequence, detail)

    def _remember(self, identity: str, entry: _JobActivity) -> OwnerActivity | None:
        previous = self._jobs.get(identity)
        notice = entry.activity
        if previous is not None and previous.settled and entry.state != previous.state:
            return None
        if previous is not None and previous.state == entry.state:
            if previous.settled == entry.settled:
                return None
            detail = notice.detail if entry.settled else previous.activity.detail
            # Either order, the row keeps the source's wording and the settled exit code.
            displayed = notice if entry.has_source or entry.settled else previous.activity
            notice = replace(
                notice, header=displayed.header, text=displayed.text, detail=detail,
                replace_sequence=previous.activity.sequence,
            )
            entry = _JobActivity(entry.state, notice, settled=True, has_source=True)
        self._jobs[identity] = entry
        if len(self._jobs) > 256:
            self._jobs.pop(next(iter(self._jobs)))
        return notice
