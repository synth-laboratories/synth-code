"""Project terminal job rows from the registered jobs source."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from math import isfinite
from pathlib import Path
from time import time_ns

from . import edition
from .cells import cell_width, fit_cells, sanitize_text
from .labels import code_label
from .limits import LIMITS

__all__ = [
    "TERMINAL", "JobRow", "job_label", "job_notice", "job_rows", "job_title", "readable_operation",
    "stop_owned_job", "tray_lines",
]

TERMINAL = frozenset({"in_doubt", "succeeded", "failed", "stopped", "timed_out", "launch_failed"})
_GLYPH = {
    "dispatch_pending": "?", "ended": "◇", "running": "◆", "stop_requested": "⏸",
    "paused": "⏸", "quota_paused": "⏸", "succeeded": "✓", "stopped": "✗",
    "failed": "✗", "launch_failed": "✗", "timed_out": "✗",
}


_OPAQUE_NAME = re.compile(r"(?:job-|temper-dag-)?[0-9a-f]{32,64}")
_HASH_SUFFIX = re.compile(r"[-_][0-9a-f]{32,64}$")


def readable_operation(operation: str) -> str:
    """A given job name without the 32-64 hex run suffix a launcher appends (`export-5805…` → `export`)."""
    stripped = _HASH_SUFFIX.sub("", operation)
    return stripped or operation


def job_title(operation: str, identity: str, node_id: str | None = None,
              attempt: int | None = None) -> str:
    """Name a job by its workflow node, then its given name, and only then a short hash."""
    if node_id:
        retried = type(attempt) is int and attempt > 1
        return f"{node_id} · attempt {attempt}" if retried else node_id
    if operation and not _OPAQUE_NAME.fullmatch(operation):
        return readable_operation(operation)
    digest = identity or operation
    digest = digest.removeprefix("job-")
    return f"{digest[:8]}…" if digest else "Job"


def job_label(operation: str, identity: str, state: str, node_id: str | None = None,
              attempt: int | None = None) -> str:
    """`<node> · <state>` or `<node> · attempt N · <state>` for workflow jobs."""
    return _join(job_title(operation, identity, node_id, attempt), state.replace("_", " "))


@dataclass(frozen=True, slots=True)
class JobRow:
    identity: str
    operation: str
    state: str
    progress: str
    tail: str
    result: str = "?"
    confidence: str = "?"
    cost: str = "?"
    duration: str = "?"
    scope: str = ""
    step: str = ""
    best: str = ""
    task: str | None = None
    started_at_ns: int | None = None
    elapsed_seconds: int | None = None
    source: tuple[str, str] | None = None
    harbor_job_id: str | None = None
    glyph_run_id: str | None = None
    node_id: str | None = None
    attempt: int | None = None
    # The second owned job of one name is `<name> · 2`, as its transcript row and footer chip say.
    ordinal: int = 1
    # From the settled `job.failed`: a failed job's row keeps `exit code N` in every state (qib7).
    exit_code: int | None = None
    # A run some pack launched: the pack to ask, and what its process accepts now.
    control_pack: str | None = None
    control_verbs: tuple[str, ...] = ()

    @property
    def title(self) -> str:
        title = job_title(self.operation, self.identity, self.node_id, self.attempt)
        return f"{title} · {self.ordinal}" if self.ordinal > 1 else title

    @property
    def selection_key(self):
        if self.source and self.glyph_run_id is not None:
            return "glyph", self.glyph_run_id
        return (*self.source, self.identity) if self.source else self.identity

    @property
    def active(self) -> bool:
        # Glyph's ended state conveys no verdict. Keep it out of the live
        # tray without relabeling the result as successful.
        if self.source and self.source[0] == "glyph" and self.state == "ended":
            return False
        return self.state not in TERMINAL and self.state != "idle"

    @property
    def stoppable(self) -> bool:
        return self.active and (self.source is None or "cancel" in self.control_verbs)

    def can_stop(self, client) -> bool:
        stop_feature = edition.FEATURE_JOB_ACTIONS.get("stop")
        return (
            self.stoppable and self.scope in ("", "shared") and client.viewer is None
            and (stop_feature is None or edition.feature_available(stop_feature))
        )

    @property
    def pill(self) -> str:
        metrics = (self.scope or self.task, self.step or self.progress, self.best, self.cost, self.duration)
        return _join(self.label, *metrics)

    @property
    def notice(self) -> str:
        if self.state in TERMINAL:
            return _join(
                self.summary,
                _metric("result", self.result),
                _metric("CI", self.confidence),
                _metric("cost", self.cost),
                self.duration,
            )
        return self.summary

    @classmethod
    def project(cls, fact, frame):
        # Terminal facts remain authoritative while the final live frame catches up.
        data = frame | fact if _text(fact, "status", "") in TERMINAL else fact | frame
        progress = _progress(data)
        elapsed = _count(data.get("elapsed_seconds"))
        # Job status records nest the node; the jobs source state carries it flat.
        node = data.get("node") if isinstance(data.get("node"), dict) else data
        node_id, attempt = node.get("node_id"), node.get("attempt")
        return cls(_text(data, "job", ""), _text(data, "operation", "Research job"),
                   _text(data, "status", "unknown"),
                   progress,
                   data.get("tail", ""),
                   result=_number(data.get("result")),
                   confidence=_interval(data.get("confidence_interval")),
                   cost=_cost(data.get("cost_usd"), data.get("budget_usd")),
                   duration=_duration(elapsed),
                   scope=data.get("scope", ""),
                   step=_metric("step", _number(data.get("step"))),
                   best=_best(data.get("best"), data.get("delta")),
                   task=data.get("task"),
                   started_at_ns=data.get("started_at_ns"),
                   elapsed_seconds=elapsed,
                   harbor_job_id=data.get("harbor_job_id"),
                   glyph_run_id=data.get("glyph_run_id"),
                   node_id=node_id if isinstance(node_id, str) and node_id else None,
                   attempt=attempt if type(attempt) is int else None,
                   exit_code=code if type(code := data.get("exit_code")) is int else None,
                   control_pack=data.get("control_pack"),
                   control_verbs=data.get("control_verbs", ()))

    @property
    def label(self):
        return f"{_GLYPH.get(self.state, '?')} {self.title}"

    def tray_label(self, now_ns: int, width: int) -> str:
        elapsed = self.elapsed_seconds
        if (
            elapsed is None
            and self.state not in TERMINAL
            and self.started_at_ns is not None
            and now_ns >= self.started_at_ns
        ):
            elapsed = (now_ns - self.started_at_ns) // 1_000_000_000
        cost = self.cost if self.cost != "?" else ""
        metrics = _join(_duration(elapsed), cost)
        state = self.state.replace("_", " ")
        heading = self.label if self.state == "running" else _join(self.label, state, self.failure)
        prefix = sanitize_text(_join(heading, self.scope, self.task or ""))
        suffix = f" · {metrics}" if metrics else ""
        available = width - cell_width(suffix)
        # Keep the state ahead of optional details at narrow widths.
        if cell_width(heading) > available:
            return fit_cells(_join(heading, metrics), width)
        if fit_cells(prefix, available) != prefix:
            prefix = fit_cells(prefix, available - 1).rstrip(" ·") + "…"
        return prefix + suffix

    @property
    def failure(self) -> str:
        """Short reason from the job's last log line, for failed jobs only."""
        return failure_reason(self.tail) if self.state in _FAILED else ""

    @property
    def exit_reason(self) -> str:
        code = self.exit_code
        return f"exit code {code}" if self.state in _FAILED and type(code) is int and code != 0 else ""

    @property
    def summary(self):
        return _join(self.label, self.state.replace("_", " "), self.failure, self.exit_reason, self.progress)

    @property
    def detail(self) -> str:
        return "\n".join(
            part for part in (self.notice, f"Job ID · {self.identity}", self.tail) if part
        )


_FAILED = frozenset({"failed", "launch_failed"})
_FAILURE_REASONS = (
    (re.compile(r"FileNotFoundError|No such file or directory|file not found", re.IGNORECASE), "missing file"),
    (re.compile(r"ModuleNotFoundError|ImportError|No module named", re.IGNORECASE), "missing module"),
    (re.compile(r"PermissionError|Permission denied", re.IGNORECASE), "permission denied"),
    (re.compile(r"MemoryError|out of memory|\bOOM\b|Killed", re.IGNORECASE), "out of memory"),
    (re.compile(r"TimeoutError|timed out", re.IGNORECASE), "timed out"),
    (re.compile(r"ConnectionError|Connection refused|connection reset", re.IGNORECASE), "connection failed"),
    (re.compile(r"\b401\b|Unauthorized|\b403\b|Forbidden", re.IGNORECASE), "access denied"),
    (re.compile(r"command not found", re.IGNORECASE), "missing command"),
)
_EXCEPTION = re.compile(r"\b([A-Z][A-Za-z]{2,40}(?:Error|Exception))\b")


def failure_reason(tail: str) -> str:
    """Humanise the last log line of a failed job: `missing file`, `value error`."""
    lines = [line.strip() for line in (tail or "").splitlines() if line.strip()]
    if not lines:
        return ""
    last = lines[-1][-LIMITS.job_failure_reason_scan_chars:]
    for pattern, reason in _FAILURE_REASONS:
        if pattern.search(last):
            return reason
    match = _EXCEPTION.search(last)
    if match is None:
        return ""
    words = re.sub(r"(?<!^)(?=[A-Z])", " ", match.group(1)).lower()
    return words.removesuffix(" exception").strip() or ""


def _join(*parts: str) -> str:
    return " · ".join(part for part in parts if part and part != "?")


def _metric(label: str, value: str) -> str:
    return f"{label} {value}" if value and value != "?" else ""


def _progress(data) -> str:
    completed, total = _count(data.get("completed")), _count(data.get("total"))
    if completed is not None and total is not None:
        progress = f"{completed}/{total}"
    elif completed is not None:
        progress = f"{completed} completed"
    elif total is not None:
        progress = f"{total} total"
    else:
        progress = ""
    errors = _count(data.get("errored"))
    if errors:
        label = "trial error" if errors == 1 else "trial errors"
        return _join(progress, f"{errors} {label}")
    return progress


def _text(data, name: str, absent: str) -> str:
    """A missing field reads as `absent`; a present non-string reads as the unknown mark."""
    value = data.get(name, absent)
    return value if isinstance(value, str) else "?"


def _count(value) -> int | None:
    """A non-negative int64 count, or None (named absence) for anything else on the wire."""
    return value if type(value) is int and 0 <= value < 2**63 else None


def _number(value) -> str:
    if type(value) is int or (type(value) is float and isfinite(value)):
        return str(value)
    return "?"


def _interval(value) -> str:
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        return "?"
    lower, upper = map(_number, value)
    if lower != "?" and upper != "?":
        return f"[{lower}, {upper}]"
    if lower != "?":
        return f"lower {lower}"
    if upper != "?":
        return f"upper {upper}"
    return "?"


def _cost(value, budget) -> str:
    def dollars(amount):
        if _number(amount) == "?":
            return "?"
        return "$" + f"{Decimal(str(amount)):f}".rstrip("0").rstrip(".") if amount % 1 else f"${int(amount)}"

    amount, cap = dollars(value), dollars(budget)
    if cap == "?":
        return amount
    if amount == "?":
        return f"cap {cap}"
    return f"{amount} / {cap}"


def _duration(seconds) -> str:
    if _count(seconds) is None:
        return "?"
    minutes, remainder = divmod(seconds, 60)
    return f"{minutes}m{remainder:02d}s" if minutes else f"{remainder}s"


def _best(value, delta) -> str:
    measured = _number(value)
    if measured == "?":
        return ""
    best = f"best {measured}"
    return best if _number(delta) == "?" else f"{best} ({delta:+g})"


def job_rows(sources):
    from .job_glyph import job_run_id
    from .job_surface import JOB_PACKS, project_job

    owned = {}
    launches: dict[str, int] = {}
    external = []
    for source_id, source in sources.items():
        plugin = source.pack.manifest.id
        if plugin not in JOB_PACKS or getattr(source, "schema", None) == "hillclimb-operator-state":
            continue
        row = project_job(plugin, source.fact, source.live)
        if not row.identity:
            continue
        if plugin == "jobs":
            previous = owned.get(row.identity)
            if previous is None or previous.state not in TERMINAL:
                owned[row.identity] = row
            if (first := getattr(source, "first_sequence", None)) is not None:
                launches[row.identity] = min(launches.get(row.identity, first), first)
        elif row.state != "unknown":
            external.append(replace(row, source=(plugin, source_id)))
    wrapped = {("glyph", job_run_id(row.identity)) for row in owned.values()}
    wrapped.update(("harbor", row.harbor_job_id) for row in owned.values() if row.harbor_job_id)
    harbor_runs = {
        row.glyph_run_id
        for row in external
        if row.source[0] == "harbor" and row.glyph_run_id is not None
    }
    rows = _numbered(owned.values(), launches)
    shared = set()
    for row in external:
        plugin = row.source[0]
        if (plugin, row.identity) in wrapped:
            continue
        if plugin == "containers" and row.glyph_run_id in harbor_runs:
            continue
        if row.glyph_run_id is not None:
            if row.glyph_run_id in shared:
                continue
            shared.add(row.glyph_run_id)
        rows.append(row)
    return sorted(rows, key=lambda row: (row.operation, row.source or ("", ""), row.identity))


def _numbered(rows, launches: Mapping[str, int] | None = None) -> list[JobRow]:
    """Owned jobs that share a name, in start order: the second reads `<name> · 2` (qia27).

    Launch order, the earliest journal seq naming each job's source: a finished job's fact can
    lack its `started_at_ns`, which ranked the first export second (qjb27), and a reattached
    client registers sources in id order, which ranked the second export first (qna27: chip
    without `· 2` on the re-pointed panel). The footer chip reads the same `ordinal`.
    """
    rows = list(rows)
    namesakes: dict[str, list[JobRow]] = {}
    for row in rows:
        if not row.node_id:
            namesakes.setdefault(job_title(row.operation, row.identity), []).append(row)
    ranks = {}
    known = launches or {}
    for group in namesakes.values():
        group.sort(key=lambda row: (row.identity not in known, known.get(row.identity, 0)))
        ranks.update((row.identity, rank) for rank, row in enumerate(group, 1))
    return [replace(row, ordinal=ranks[row.identity]) if ranks.get(row.identity, 1) > 1 else row for row in rows]


def tray_lines(jobs, selected, limit, *, width=None, now_ns=None):
    if limit <= 0:
        return []
    room = limit if len(jobs) <= limit else limit - 1
    index = next((i for i, job in enumerate(jobs) if job.selection_key == selected), 0)
    start = max(0, index - room + 1)
    now_ns = time_ns() if now_ns is None else now_ns
    rows = [
        ("selection" if job.selection_key == selected else "status",
         job.tray_label(now_ns, width) if width is not None else job.summary)
        for job in jobs[start:start + room]
    ]
    if len(jobs) > room:
        rows.append(("muted", f"+{len(jobs) - room} more"))
    return rows


def job_notice(event):
    """Render only the registered job packs' durable state facts."""
    from .job_surface import source_job_notice

    return source_job_notice(event)


def stop_owned_job(client, row) -> str | dict:
    if not row.can_stop(client):
        raise ValueError("job_stop_read_only")
    if row.control_pack is not None:
        from .pack_controls import control_run

        return f"{row.title} · {control_run(client, row.control_pack, 'cancel', row.identity)}"
    from .research_jobs import STOP_ALREADY_FINISHED, Job

    workspace = Path(client.send("describe")["target"])
    job = Job(client.state, client.run, workspace, row.operation)
    if row.identity != job.identity:
        raise ValueError("job_identity_mismatch")
    try:
        result = job.stop(require_active=True)
    except ValueError as error:
        if str(error) == STOP_ALREADY_FINISHED:
            from .research_job_launch_custody import record_stop_refused

            # The journaled fact paints `Stop ignored · <name> already finished`; no local text (06B).
            record_stop_refused(client, job, row.operation)
            return {"refused": "already_finished"}
        raise
    return f"{row.operation} · {code_label(result['state'])}"


def refuse_outlived_stop(client, row) -> dict:
    """The owner confirmed Stop after the job finished or was replaced: journal `job.stop.refused`.

    The same record the CLI's `stop` makes; the `Stop ignored · <name> already finished` row is
    painted from that fact in every attached and reattached view, never as local text (06B).
    """
    from types import SimpleNamespace

    from .research_job_launch_custody import record_stop_refused
    from .research_jobs import Job

    workspace = Path(client.send("describe")["target"])
    current = Job(client.state, client.run, workspace, row.operation)
    reason = "already_finished" if current.identity == row.identity else "replaced"
    record_stop_refused(client, SimpleNamespace(identity=row.identity), row.operation, reason=reason)
    return {"refused": reason}


def project_tray(jobs, identities, selected, stop_candidate, client, view, width, *, blocked, stop_row=None):
    """Tie stop confirmation to an actionable row present in the frame being painted.

    An armed Stop stays on screen until the owner answers it, bound to the job it was armed on
    (STOP_ROW), even after that job finished and left the tray: a prompt that is not painted
    must never take the `y` (qjb27 06B). The prompt names the job as its row does (`… · 2`).
    """
    if blocked:
        return [], None, None, None
    if selected not in identities:
        selected = None
    rows = tray_lines(jobs, selected, min(LIMITS.job_tray_rows_max, max(0, view - 5)), width=width)
    row = jobs[identities.index(selected)] if selected in identities else None
    painted_stop = None
    if (
        stop_candidate == selected and row is not None and row.can_stop(client)
        and any(style == "selection" for style, _ in rows)
    ):
        painted_stop = stop_candidate
        rows = [(style, _stop_prompt(row, width) if style == "selection" else label)
                for style, label in rows]
    elif (
        stop_candidate is not None and stop_candidate not in identities
        and stop_row is not None and stop_row.selection_key == stop_candidate
    ):
        painted_stop = stop_candidate
        rows = [("selection", _stop_prompt(stop_row, width)), *rows]
    return rows, selected, stop_candidate, painted_stop


def _stop_prompt(row, width) -> str:
    """`Stop merchant-transactions-export · 2? [y/n]`; a long name is cut, never the `[y/n]`."""
    from .labels import fit_name

    title = row.title
    room = (width or 0) - cell_width("Stop ? [y/n]")
    if width is not None and cell_width(title) > room > 1:
        title = fit_name(title, room)
    return f"Stop {title}? [y/n]"
