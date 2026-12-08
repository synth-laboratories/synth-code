"""Project terminal job rows from the registered jobs source."""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from math import isfinite
from pathlib import Path
from time import time_ns

from . import edition
from .cells import cell_width, fit_cells, sanitize_text
from .limits import LIMITS

__all__ = ["TERMINAL", "JobRow", "job_notice", "job_rows", "stop_owned_job", "tray_lines"]

TERMINAL = frozenset({"in_doubt", "succeeded", "failed", "stopped", "timed_out", "launch_failed"})
_GLYPH = {
    "dispatch_pending": "?", "running": "◆", "stop_requested": "⏸",
    "paused": "⏸", "quota_paused": "⏸", "succeeded": "✓", "stopped": "✗",
    "failed": "✗", "launch_failed": "✗", "timed_out": "✗",
}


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

    @property
    def selection_key(self):
        if self.source and self.glyph_run_id is not None:
            return "glyph", self.glyph_run_id
        return (*self.source, self.identity) if self.source else self.identity

    @property
    def active(self) -> bool:
        return self.state not in TERMINAL and self.state != "idle"

    @property
    def stoppable(self) -> bool:
        return self.source is None and self.active

    def can_stop(self, client) -> bool:
        return (
            self.stoppable and self.scope in ("", "shared")
            and client.viewer is None and client.edition == edition.Edition.BETA
            and edition.BUILD_EDITION == edition.Edition.BETA
        )

    @property
    def pill(self) -> str:
        metrics = (self.scope or self.task, self.step or self.progress, self.best, self.cost, self.duration)
        return " · ".join((self.label, *(value for value in metrics if value)))

    @property
    def notice(self) -> str:
        if self.state in TERMINAL:
            return (
                f"{self.summary} · result {self.result} · CI {self.confidence}"
                f" · cost {self.cost} · duration {self.duration}"
            )
        return self.summary

    @classmethod
    def project(cls, fact, frame):
        # Terminal facts remain authoritative while the final live frame catches up.
        data = frame | fact if _text(fact, "status", "") in TERMINAL else fact | frame
        progress = f"{_number(data.get('completed'))}/{_number(data.get('total'))}"
        if errors := _count(data.get("errored")):
            progress += f" · {errors} trial error" if errors == 1 else f" · {errors} trial errors"
        elapsed = _count(data.get("elapsed_seconds"))
        return cls(_text(data, "job", ""), _text(data, "operation", "Research job"),
                   _text(data, "status", "unknown"),
                   progress,
                   data.get("tail", ""),
                   result=_number(data.get("result")),
                   confidence=_interval(data.get("confidence_interval")),
                   cost=_cost(data.get("cost_usd"), data.get("budget_usd")),
                   duration=_duration(elapsed),
                   scope=data.get("scope", ""),
                   step=f"step {_number(data['step'])}" if "step" in data else "",
                   best=_best(data.get("best"), data.get("delta")),
                   task=data.get("task"),
                   started_at_ns=data.get("started_at_ns"),
                   elapsed_seconds=elapsed,
                   harbor_job_id=data.get("harbor_job_id"),
                   glyph_run_id=data.get("glyph_run_id"))

    @property
    def label(self):
        return f"{_GLYPH.get(self.state, '?')} {self.operation}"

    def tray_label(self, now_ns: int, width: int) -> str:
        elapsed = self.elapsed_seconds
        if (
            elapsed is None
            and self.state not in TERMINAL
            and self.started_at_ns is not None
            and now_ns >= self.started_at_ns
        ):
            elapsed = (now_ns - self.started_at_ns) // 1_000_000_000
        duration = "?"
        if elapsed is not None:
            minutes, seconds = divmod(elapsed, 60)
            duration = f"{minutes}m{seconds:02d}s" if minutes else f"{seconds}s"
        scope = self.scope or "?"
        if self.state == "quota_paused":
            chip = "quota paused"
        else:
            chip = self.cost if self.cost != "?" else "cost ?"
        suffix = f" · {duration} · {chip}"
        lead = f"{self.label} · {scope}"
        task = sanitize_text(self.task or "?")
        suffix_width = cell_width(suffix)
        available = width - suffix_width
        # Compare sanitized text: fit_cells expands tabs, so a raw tab would never match.
        prefix = sanitize_text(f"{lead} · {task}")
        if available < 4:
            return fit_cells(f"{self.label} · {chip}", width)
        if fit_cells(prefix, available) != prefix:
            prefix = fit_cells(prefix, available - 1).rstrip(" ·") + "…"
        return prefix + suffix

    @property
    def summary(self):
        return f"{self.label} · {self.state} · {self.progress}"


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
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return f"[{_number(value[0])}, {_number(value[1])}]"
    return "?"


def _cost(value, budget) -> str:
    def dollars(amount):
        if _number(amount) == "?":
            return "?"
        return "$" + f"{Decimal(str(amount)):f}".rstrip("0").rstrip(".") if amount % 1 else f"${int(amount)}"

    amount = dollars(value)
    return amount if budget is None else f"{amount} / {dollars(budget)}"


def _duration(seconds) -> str:
    if _number(seconds) == "?" or seconds < 0:
        return "?"
    return f"{seconds / 60:.1f}m" if seconds >= 60 else f"{seconds:.1f}s"


def _best(value, delta) -> str:
    if value is None:
        return ""
    best = f"best {_number(value)}"
    return best if _number(delta) == "?" else f"{best} ({delta:+g})"


def job_rows(sources):
    from .job_glyph import job_run_id
    from .job_surface import JOB_PACKS, project_job

    owned = {}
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
        elif row.state != "unknown":
            external.append(replace(row, source=(plugin, source_id)))
    wrapped = {("glyph", job_run_id(row.identity)) for row in owned.values()}
    wrapped.update(("harbor", row.harbor_job_id) for row in owned.values() if row.harbor_job_id)
    harbor_runs = {
        row.glyph_run_id
        for row in external
        if row.source[0] == "harbor" and row.glyph_run_id is not None
    }
    rows = [*owned.values()]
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


def stop_owned_job(client, row):
    if not row.can_stop(client):
        raise ValueError("job_stop_read_only")
    from .research_jobs import Job

    workspace = Path(client.send("describe")["target"])
    job = Job(client.state, client.run, workspace, row.operation)
    if row.identity != job.identity:
        raise ValueError("job_identity_mismatch")
    result = job.stop()
    return f"{row.operation} · {result['state']}"


def project_tray(jobs, identities, selected, stop_candidate, client, view, width, *, blocked):
    """Tie stop confirmation to an actionable row present in the frame being painted."""
    if blocked:
        return [], None, None, None
    if selected not in identities:
        selected = None
    rows = tray_lines(jobs, selected, min(LIMITS.job_tray_rows_max, max(0, view - 5)), width=width)
    row = jobs[identities.index(selected)] if selected in identities else None
    if stop_candidate != selected or not rows or row is None or not row.can_stop(client):
        stop_candidate = None
    painted_stop = stop_candidate if any(style == "selection" for style, _ in rows) else None
    if painted_stop is not None:
        rows = [(style, f"Stop {row.operation}? [y/n]" if style == "selection" else label)
                for style, label in rows]
    return rows, selected, stop_candidate, painted_stop
