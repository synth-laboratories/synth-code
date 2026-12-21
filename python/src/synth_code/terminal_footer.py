"""Read and fit the terminal-owned run and accounting footer."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from os import environ
from pathlib import PurePath
from typing import TYPE_CHECKING, Any

from .cells import cell_width, fit_cells, sanitize_text
from .labels import fit_name
from .limits import LIMITS
from .model_picker import configured_binding
from .subscriptions import preview_tier
from .redact import redact
from .rex_panel_count import RexPanelStatus
from .turn_status import IDLE, TurnStatus

if TYPE_CHECKING:
    from .job_tray import JobRow
    from .subscriptions import Allowance

_SEPARATOR = " · "
_REFRESH_SECONDS = LIMITS.footer_accounting_refresh_seconds
_UNKNOWN = "?"
_JOB_SURFACE = re.compile(r"job-[0-9a-f]{32}")
_JOB_ID = re.compile(r"[0-9a-f]{64}")
_OPAQUE_JOB_LABEL = re.compile(r"(?:job-)?[0-9a-f]{32,64}(?=$|[: ·])")
_JOB_STATUS = re.compile(r"[a-z][a-z_]{0,23}")
_OPAQUE_QUEUE_LABEL = re.compile(r"queue-[0-9a-f]{16,64}(?=$|[: ·])")


@dataclass(frozen=True, slots=True)
class Accounting:
    settled_micros: int | None = None
    ceiling_micros: int | None = None
    quota: Allowance | None = None


def read_accounting() -> Accounting:
    """Read the verified account and corresponding lease without renewing the lease."""
    from . import enrollment, subscriptions
    from .account_http import AdapterError
    from .synth_authority import AuthorityRefused

    try:
        base, bearer, identity = enrollment.scoped_identity()
    except (AdapterError, AuthorityRefused, ImportError):
        return Accounting()
    reading = subscriptions.allowance(base, bearer, identity["org_id"])
    quota = reading if isinstance(reading, subscriptions.Allowance) else None
    try:
        record, metadata = enrollment.own_record()
        if (record is not None and record.expires_at > datetime.now(UTC).timestamp()
                and metadata.get("binding") == identity):
            budget = enrollment.session_budget(record, metadata)
            ceiling = budget["ceiling_micros"]
            settled = budget.get("settled_micros")
            return Accounting(settled if type(settled) is int and 0 <= settled <= ceiling else None,
                              ceiling, quota)
    except (AdapterError, AuthorityRefused, KeyError, ValueError):
        return Accounting(quota=quota)
    return Accounting(quota=quota)


def accounting_enabled(viewer, profile, connection_status):
    return (
        viewer is None
        and profile.get("core") == "inkling-2-mini"
        and not connection_status
        and environ.get("SYNTH_CODE_FIXTURE") != "1"
    )


class FooterAccounting:
    """One in-flight read per owner terminal, scheduled off the render thread."""

    def __init__(self):
        self.pending = None
        self.reading = Accounting()
        self.refresh_at = 0

    def update(self, submit, now, enabled):
        if not enabled:
            self.reading = Accounting()
            self.pending = None
            self.refresh_at = 0
            return self.reading
        if self.pending is not None and self.pending.done():
            try:
                self.reading = self.pending.result()
            except Exception:  # noqa: BLE001 -- isolate all optional account read failures from the TUI.
                self.reading = Accounting()
            self.pending = None
            self.refresh_at = now + _REFRESH_SECONDS
        if self.pending is None and now >= self.refresh_at:
            self.pending = submit(read_accounting)
        return self.reading

    def wait_ms(self, now, enabled):
        if not enabled or self.pending is not None:
            return None
        return max(0, round((self.refresh_at - now) * 1000))


def _dollars(amount: Decimal | None) -> str:
    if amount is None:
        return _UNKNOWN
    return "$" + (format(amount, "f").rstrip("0").rstrip(".") if amount % 1 else str(int(amount)))


def _micros(amount: int | None) -> str:
    return _dollars(Decimal(amount).scaleb(-6) if amount is not None else None)


@dataclass(frozen=True, slots=True)
class _FactCell:
    """One accounting fact rendered at the wide and the compact footer widths."""

    wide: str
    compact: str


def _lease_cell(budget: Accounting) -> _FactCell | None:
    """Return the lease cell, or None when no lease ceiling applies."""
    if budget.ceiling_micros is None:
        return None
    cap = _micros(budget.ceiling_micros)
    if budget.settled_micros is None:
        # The ceiling is a real fact; only the settled spend is unknown.
        return _FactCell(f"lease spend unavailable / {cap}", f"lease cap {cap}")
    spent = f"{_micros(budget.settled_micros)}/{cap}"
    return _FactCell(f"lease {spent}", spent)


def _quota_cell(quota: Allowance | None) -> _FactCell | None:
    """Return the quota cell, or None when no quota applies."""
    if quota is None:
        return None
    remaining = _dollars(quota.remaining)
    reset = datetime.fromisoformat(quota.reset_at).astimezone(UTC)
    return _FactCell(f"quota {remaining} ({reset:%m-%d %H:%MZ})", f"q {remaining} ({reset:%m-%d})")


def _surface_tray_entry(
    surface: Any, jobs: Mapping[str, JobRow] | None = None, stale_sources: frozenset[str] = frozenset(),
    panel_labels: Mapping[str, str] | None = None,
) -> tuple[str, str, bool, bool, bool, str] | None:
    """Read panel visibility independently of the job's outcome."""
    if isinstance(surface, Mapping):
        intent = surface.get("intent")
        raw_vis = (
            intent.get("visibility")
            if isinstance(intent, Mapping) and intent.get("visibility") is not None
            else surface.get("visibility")
        )
        visibility = str(raw_vis.value if hasattr(raw_vis, "value") else (raw_vis or "hidden_warm")).lower()
        status = str(surface.get("status") or "active").lower()
        if visibility == "retired" or status == "retired":
            return None
        identity = surface.get("surface_id") or surface.get("panel_id")
        payload = surface.get("payload")
        raw_title = surface.get("title") or identity or "Panel"
        badged = bool(surface.get("badged", False))
        stale = bool(surface.get("stale", False)) or status == "stale"
        crashed = bool(surface.get("crashed", False)) or status == "crashed"
    else:
        if getattr(surface, "is_live", True) is False:
            return None
        intent_obj = getattr(surface, "intent", None)
        raw_vis = getattr(intent_obj, "visibility", None) if intent_obj is not None else getattr(surface, "visibility", None)
        visibility = str(raw_vis.value if hasattr(raw_vis, "value") else (raw_vis or "hidden_warm")).lower()
        raw_status = getattr(surface, "status", "active")
        status = str(raw_status.value if hasattr(raw_status, "value") else (raw_status or "active")).lower()
        if visibility == "retired" or status == "retired":
            return None
        identity = getattr(surface, "surface_id", None) or getattr(surface, "panel_id", None)
        payload = getattr(surface, "payload", None)
        raw_title = getattr(surface, "title", None) or identity or "Panel"
        badged = bool(getattr(surface, "badged", False))
        stale = bool(getattr(surface, "stale", False)) or status == "stale"
        crashed = bool(getattr(surface, "crashed", False)) or status == "crashed"

    source = payload.get("source") if isinstance(payload, Mapping) else None
    if not isinstance(source, str) and isinstance(identity, str) and _JOB_SURFACE.fullmatch(identity):
        source = identity
    job = jobs.get(source) if jobs and isinstance(source, str) else None
    outcome = ""
    if job is not None:
        operation = job.operation
        if job.node_id:
            raw_title = job.title
        elif _OPAQUE_JOB_LABEL.match(operation) or operation in {"", "Research job"}:
            task = job.task
            raw_title = task if isinstance(task, str) and task and not _OPAQUE_JOB_LABEL.match(task) else "Job"
        else:
            from .job_tray import readable_operation

            raw_title = readable_operation(operation)
            # The second job of one name reads `· 2`, as its job row does (qia27): the row's own
            # ordinal, so the chip's number and state belong to the one job it tracks (qjb27).
            if job.ordinal > 1:
                raw_title = f"{raw_title} · {job.ordinal}"
        if job.state != "unknown" and _JOB_STATUS.fullmatch(job.state):
            outcome = job.state.replace("_", " ").capitalize()
        stale = stale or source in stale_sources
    elif _OPAQUE_JOB_LABEL.match(str(raw_title)):
        raw_title = "Job"
    elif _OPAQUE_QUEUE_LABEL.match(str(raw_title)):
        raw_title = (panel_labels or {}).get(identity, "Queue")
    cleaned, _ = redact(str(raw_title))
    title = sanitize_text(cleaned).strip() or "Panel"
    return title, visibility, badged, stale, crashed, outcome


def format_panel_tray(
    surfaces: Iterable[Any] | None,
    *,
    max_items: int = 6,
    max_title_chars: int = 24,
    jobs: Mapping[str, JobRow] | None = None,
    stale_sources: frozenset[str] = frozenset(),
    panel_labels: Mapping[str, str] | None = None,
) -> str:
    """Format a compact live panel tray such as ``[1: Proof & Review ●] [2: Tutor ○]``.

    Returns ``""`` when no live (non-retired) surfaces exist so the standard footer
    remains completely unchanged when no dynamic panels are registered.
    """
    if not surfaces:
        return ""
    live: list[tuple[str, str, bool, bool, bool, str]] = []
    for item in surfaces:
        parsed = _surface_tray_entry(item, jobs, stale_sources, panel_labels)
        if parsed is not None:
            live.append(parsed)
    if not live:
        return ""

    limit = max(1, int(max_items))
    shown = live[:limit]
    chips: list[str] = []
    seen: dict[str, int] = {}
    for idx, (title, visibility, badged, stale, crashed, outcome) in enumerate(shown, start=1):
        # Two chips of one name are told apart as the job rows are: `merchant-…-export · 2` (qia27).
        seen[title] = seen.get(title, 0) + 1
        if seen[title] > 1:
            title = f"{title} · {seen[title]}"
        title_display = fit_name(title, max_title_chars) if max_title_chars > 1 else title
        dot = "●" if visibility == "visible" else "◉" if badged else "○"
        if crashed:
            reachability = "✕"
        elif outcome:
            # A finished job's state is final; a bare `!` for its stalled view read as a fault (qfu27 D5),
            # and a hidden panel's `○` beside `Failed` read as an unexplained mark (02B).
            reachability = ""
        else:
            reachability = f"{dot} stale" if stale else dot
        badge = " ".join(filter(None, (outcome, reachability)))
        chips.append(f"[{idx}: {title_display} {badge}]")
    if len(live) > limit:
        chips.append(f"+{len(live) - limit}")
    return " ".join(chips)


def panel_count_cell(live: int, mounted: int | None = None, hidden: int = 0) -> str:
    """`4 panels · 1 hidden`: the count the Views pane lists, and how many had no room (qha39).

    The Views pane lists the mounted panels; a panel unmounted after its content was removed
    leaves the count with it (qjb39: `4 panels` with three listed). Tray surfaces count only
    when no mount is known.
    """
    count = mounted or live
    cell = f"{count} panel" if count == 1 else f"{count} panels"
    return f"{cell} · {hidden} hidden" if 0 < hidden <= count else cell


def _live_panel_count(surfaces: Iterable[Any] | None) -> int:
    if not surfaces:
        return 0
    return sum(1 for item in surfaces if _surface_tray_entry(item) is not None)


def _usage_ring_glyph(state: Any, remaining_fraction: float | None) -> str:
    from .model_ui.rate_limits_schema import RingState

    if state in (RingState.SIGNED_OUT, RingState.UNAVAILABLE) or remaining_fraction is None:
        return "◌"
    if state is RingState.EXHAUSTED:
        return "○"
    if remaining_fraction >= 0.875:
        return "●"
    if remaining_fraction >= 0.625:
        return "◕"
    if remaining_fraction >= 0.375:
        return "◑"
    if remaining_fraction >= 0.125:
        return "◔"
    return "○"


def _usage_cell(usage: Any) -> _FactCell | None:
    """Return the active Core usage ring cell, or None when unmeasured."""
    if usage is None:
        return None
    if isinstance(usage, str):
        clean = sanitize_text(usage).strip()
        return _FactCell(clean, clean) if clean else None

    from .model_ui.rate_limits import AccountUsageSummary, RateLimitTracker
    from .model_ui.rate_limits_schema import RingState

    summary = usage.summary() if isinstance(usage, RateLimitTracker) else usage
    if not isinstance(summary, AccountUsageSummary) or summary.core_snapshot is None:
        return None
    glyph = _usage_ring_glyph(summary.core_ring_state, summary.core_ring_remaining_fraction)
    wide = sanitize_text(f"{glyph} {summary.tui_status_line()}")
    if summary.core_ring_remaining_fraction is not None:
        pct = round(summary.core_ring_remaining_fraction * 100)
        compact = f"{glyph} {pct}%"
    elif summary.core_ring_state is RingState.SIGNED_OUT:
        compact = f"{glyph} signed out"
    else:
        compact = f"{glyph} usage n/a"
    return _FactCell(wide, sanitize_text(compact))


def _resolve_picker_core_state(model_picker: Any) -> tuple[str | None, str | None, str | None]:
    """Read `(model_id, effort, pending_effort_display)` from a live `UnifiedModelPicker`."""
    if model_picker is None:
        return None, None, None
    from .model_ui import TuiModelPicker, UnifiedModelPicker

    if isinstance(model_picker, TuiModelPicker):
        picker = model_picker.picker
    elif isinstance(model_picker, UnifiedModelPicker):
        picker = model_picker
    else:
        return None, None, None
    if "core" not in picker.roles:
        return None, None, None
    binding = picker.binding("core")
    pending = binding.pending_effort.display_state if binding.pending_effort is not None else None
    effort = binding.effort.value if binding.effort is not None else None
    return binding.model_id, effort, pending


def _resolve_core_usage(rate_limits: Any) -> Any:
    if rate_limits is None:
        return None
    if isinstance(rate_limits, str):
        return rate_limits
    from .model_ui.rate_limits import AccountUsageSummary, RateLimitTracker

    if isinstance(rate_limits, RateLimitTracker):
        return rate_limits.summary()
    if isinstance(rate_limits, AccountUsageSummary):
        return rate_limits
    return None


# A shortened model, effort or folder keeps at least this many cells (three letters and "…").
_SEGMENT_MIN_CELLS = LIMITS.footer_segment_min_cells


@dataclass(frozen=True, slots=True)
class Footer:
    model: str | None = None
    effort: str | None = None
    folder: str | None = None
    approval: str | None = None
    accounting: Accounting = Accounting()
    # The live turn's typed status and the clock it is read at, so the elapsed timer
    # advances on every frame even when no tokens arrive.
    status: TurnStatus = IDLE
    now: float = 0.0
    rex_panels: int | RexPanelStatus | None = None
    panel_surfaces: tuple[Any, ...] = ()
    service_tier: str | None = None
    pending_effort: str | None = None
    core_usage: Any = None
    panel_jobs: Mapping[str, JobRow] | None = None
    stale_panel_sources: frozenset[str] = frozenset()
    panel_labels: Mapping[str, str] | None = None
    # The Views pane's own counts: mounted panels and those the router had no room to place.
    mounted_panels: int | None = None
    hidden_panels: int = 0

    @classmethod
    def project(
        cls,
        profile,
        models,
        turn,
        workspace,
        accounting,
        *,
        status=IDLE,
        now=0.0,
        rex_panels=None,
        panel_surfaces: Iterable[Any] = (),
        service_tiers=None,
        model_picker: Any = None,
        rate_limits: Any = None,
        pending_effort: str | None = None,
        panel_jobs: Iterable[JobRow] = (),
        stale_panel_sources: frozenset[str] = frozenset(),
        panel_labels: Mapping[str, str] | None = None,
        mounted_panels: int | None = None,
        hidden_panels: int = 0,
    ):
        provider = profile.get("core") if profile else None
        configured_model, configured_effort, details = configured_binding("core", provider, models)
        if turn and turn["role"] == "core":
            model = turn["model"]
            effort = turn["effort"] or details.get("default")
            tier = turn.get("service_tier")
        else:
            model, effort = configured_model, configured_effort
            tier = (service_tiers or {}).get(("core", provider, model or provider))
        picker_model, picker_effort, picker_pending = _resolve_picker_core_state(model_picker)
        if model is None and picker_model is not None:
            model = picker_model
        if effort is None and picker_effort is not None:
            effort = picker_effort
        resolved_pending = pending_effort if pending_effort is not None else picker_pending
        permission = profile.get("permissions", "manual") if profile else None
        approval = {"manual": "Manual", "yolo": "YOLO"}.get(permission)
        folder = PurePath(workspace).name if workspace else None
        return cls(
            model,
            effort,
            folder,
            approval,
            accounting,
            status,
            now,
            rex_panels,
            tuple(panel_surfaces or ()),
            preview_tier(tier, details) if tier else None,
            resolved_pending,
            _resolve_core_usage(rate_limits),
            {f"job-{job.identity[:32]}": job for job in panel_jobs
             if job.source is None and _JOB_ID.fullmatch(job.identity)},
            stale_panel_sources,
            panel_labels,
            mounted_panels,
            hidden_panels,
        )

    def fit(self, width: int) -> str:
        label = self.status.label(self.now)
        if not label:
            return self._fit_detail(width)
        # The status leads and is never squeezed out by the model or accounting cells.
        rest = width - cell_width(label) - len(_SEPARATOR)
        if rest <= 0:
            return fit_cells(label, width)
        return label + _SEPARATOR + self._fit_detail(rest)

    def _fit_detail(self, width: int) -> str:
        approval = self.approval or _UNKNOWN
        # An absent lease or quota is not a blocker: no such limit applies to this
        # route, so the footer shows nothing rather than an alarming "unavailable".
        facts = tuple(
            cell
            for cell in (
                _lease_cell(self.accounting),
                _quota_cell(self.accounting.quota),
                _usage_cell(self.core_usage),
            )
            if cell is not None
        )
        panels = self.rex_panels
        if panels is RexPanelStatus.NO_REX:
            panel_cells = compact_panels = ("no Rex",)
        elif panels is None:
            panel_cells = compact_panels = ()
        else:
            label = "Rex panel" if panels == 1 else "Rex panels"
            # One form at every width, so the count reads the same as the footer narrows.
            panel_cells = compact_panels = (f"{panels} {label}",)
        tray = format_panel_tray(self.panel_surfaces, jobs=self.panel_jobs, stale_sources=self.stale_panel_sources,
                                 panel_labels=self.panel_labels)
        if tray:
            live_count = _live_panel_count(self.panel_surfaces)
            tray_cells: tuple[str, ...] = (tray,)
            compact_tray = (format_panel_tray(
                self.panel_surfaces, jobs=self.panel_jobs, stale_sources=self.stale_panel_sources, max_title_chars=18,
                panel_labels=self.panel_labels,
            ),)
            count_tray = (panel_count_cell(live_count, self.mounted_panels, self.hidden_panels),)
        elif self.mounted_panels:
            # The Views list draws a panel the tray has not read yet (qra19: `0 Rex panels` beside
            # the Atlas card): the footer counts what the Views list draws, never 0.
            tray_cells = compact_tray = count_tray = (
                panel_count_cell(0, self.mounted_panels, self.hidden_panels),)
        else:
            tray_cells = compact_tray = count_tray = ()
        if panels == 0 and tray_cells:
            # "0 Rex panels" beside an open panel reads as "no panel open": the tray counts them.
            panel_cells = compact_panels = ()
        wide = (approval, *panel_cells, *tray_cells, *(cell.wide for cell in facts))
        compact_facts = tuple(cell.compact for cell in facts)
        effort_display = self.pending_effort or self.effort
        detail = tuple(
            sanitize_text(value)
            for value in (
                " ".join(filter(None, (self.model or _UNKNOWN, self.service_tier))),
                *([effort_display] if effort_display else ()),
                self.folder or _UNKNOWN,
            )
        )
        full = _SEPARATOR.join(detail + wide)
        if cell_width(full) <= width:
            return full
        compact = (approval, *compact_panels, *compact_tray, *compact_facts)
        combined = _SEPARATOR.join(detail + compact)
        if cell_width(combined) <= width:
            return combined
        if tray and live_count > 1:
            compact = (approval, *compact_panels, *count_tray, *compact_facts)
        core = _SEPARATOR.join(compact)
        # Whole segments drop by priority (effort, then the session folder, then the model); none
        # is cut mid-word (qhb23: `gpt-6.… · medi…` at 80 columns). The session name outlasts the
        # effort (qvb23: `qvb23` dropped at 80 columns once subagents showed).
        model, *middle, folder = detail
        for kept in ((model, folder), (model,)) if middle else ((model,),):
            shown = _SEPARATOR.join((*kept, core))
            if cell_width(shown) <= width:
                return shown
        if cell_width(core) <= width:
            return core
        cells = [cell for cell in compact if cell]
        while len(cells) > 1 and cell_width(_SEPARATOR.join(cells)) > width:
            cells.pop()
        line = _SEPARATOR.join(cells)
        # Only a lone segment wider than the pane is cut, and it ends with `…`.
        return line if cell_width(line) <= width else fit_cells(line, width - 1) + "…"
