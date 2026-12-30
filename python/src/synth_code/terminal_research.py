"""Live TUI Research sidebar section and Experiments disclosure (SUB-651..SUB-654)."""

from __future__ import annotations

import curses
import os
import re
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .cells import cell_width, sanitize_text
from .commands import AskFiles
from .labels import code_label
from .limits import LIMITS
from .research_lite import (
    RESEARCH_ORDER,
    EvidenceState,
    ExperimentRow,
    ExperimentsDisclosureProjection,
    ForgeInspection,
    IndexHit,
    IndexSearchSession,
    ResearchLiteClient,
    ResearchLiteError,
    ResearchSidebarEntry,
    ResearchStatus,
    linked_from_lines,
    open_hit,
)
from .research_lite_types import research_status_label
from .terminal_automations import (
    COLLAPSED,
    COLLAPSED_RIGHT,
    _append_wrapped,
    _fit_ellipsis,
    _format_aligned_row,
    _format_header_pair,
)
from .view import _SPLIT_KEYS

if TYPE_CHECKING:
    from .terminal_index_ask import IndexAskView
    from .terminal_trials import EvidenceCursor


def __getattr__(name: str):
    if name in ("EvidenceCursor", "progress_lines", "replay_matches", "rollouts", "trace_summary"):
        from . import terminal_trials

        value = getattr(terminal_trials, name)
    elif name == "_render_rhodes_detail":
        from .terminal_trials import render_rhodes_detail as value
    elif name in ("IndexAskView", "typed_command"):
        from . import terminal_index_ask

        value = getattr(terminal_index_ask, name)
    elif name == "index_target":
        from . import index_target as value
    elif name in ("NO_MATCH", "about_hits", "exact_place", "hit_details", "mark", "not_shown"):
        from . import research_index_text

        value = getattr(research_index_text, name)
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value

__all__ = [
    "ResearchActionOutcome", "ResearchPane", "experiments_disclosure_label", "register_research_keys",
    "render_composer_disclosure_row", "render_experiments_rows", "render_research_section",
]

_REFRESH_SECONDS = LIMITS.rex_panel_count_refresh_seconds
_LIST_SECONDS = LIMITS.journal_poll_seconds
_ORDER_RANK: Mapping[str, int] = {name: idx for idx, name in enumerate(RESEARCH_ORDER)}
_ENTER = frozenset({10, 13, "\n", "\r"})
_ESC = frozenset({27, "esc"})
_BACKSPACE = frozenset({curses.KEY_BACKSPACE, 127, 8, "\x7f", "\x08"})
_DOWN = frozenset({"j", curses.KEY_DOWN})
_UP = frozenset({"k", curses.KEY_UP})
_TITLES: Mapping[str, str] = {"forge": "Forge", "rhodes": "Rhodes", "index": "Index", "hillclimb": "Hillclimb", "experiments": "Experiments"}


def register_research_keys() -> None:
    """Register F5 escape sequences with the terminal input decoder."""
    _SPLIT_KEYS.setdefault("\x1b[15~", curses.KEY_F5)
    _SPLIT_KEYS.setdefault("\x1b[[E", curses.KEY_F5)


@dataclass(frozen=True, slots=True)
class ResearchActionOutcome:
    """Typed result of handling one keyboard event in the Research pane."""

    handled: bool
    close_panel: bool = False
    notice: str = ""
    opened_surface: str | None = None
    command: str | None = None  # A slash command that was typed here, for the terminal to run.


def _trial_style(state: str, *, selected: bool, focused: bool) -> str:
    return "selection" if (selected and focused) else {"running": "task-running", "completed": "task-done", "failed": "task-failed"}.get(state, "muted")
def _ordered_entries(status: ResearchStatus | None) -> tuple[ResearchSidebarEntry, ...]:
    return () if (status is None or not status.sidebar) else tuple(sorted(status.sidebar, key=lambda e: _ORDER_RANK.get(e.id, len(RESEARCH_ORDER))))
def _step(current: int, size: int, key: int | str) -> int | None:
    if size <= 0: return None
    return min(size - 1, current + 1) if key in _DOWN else max(0, current - 1) if key in _UP else None
def _tree_prefix(idx: int, total: int, selected: bool) -> str:
    return f"{'› ' if selected else '  '}{'└ ' if idx == total - 1 else '├ '}"


def experiments_disclosure_label(projection: ExperimentsDisclosureProjection | None, *, expanded: bool = False, compact: bool = False) -> str:
    """Right-aligned Experiments disclosure label; empty when Rhodes is not enabled."""
    if projection is None or not projection.enabled: return ""
    chevron, total, active = ("⌄" if expanded else COLLAPSED_RIGHT), len(projection.rows), sum(1 for r in projection.rows if r.active)
    if total == 0: return f"Experiments {chevron}"
    return f"Experiments ({total} · {active} active) {chevron}" if (not compact and active > 0) else f"Experiments ({total}) {chevron}"

def render_composer_disclosure_row(
    width: int, *, automations_summary: str = "", automations_open: bool = False,
    experiments: ExperimentsDisclosureProjection | None = None, experiments_open: bool = False,
) -> tuple[str, str] | None:
    """Render composer-bottom disclosure row (Automations left, Experiments right)."""
    if width <= 0 or experiments is None or not experiments.enabled: return None
    left = f"{'⌄' if automations_open else COLLAPSED} {automations_summary}" if automations_summary else ""
    right = experiments_disclosure_label(experiments, expanded=experiments_open, compact=False)
    if left and cell_width(sanitize_text(left)) + cell_width(sanitize_text(right)) + 1 > width:
        right = experiments_disclosure_label(experiments, expanded=experiments_open, compact=True)
    return ("brand" if (experiments_open or automations_open) else "side", _format_header_pair(left, right, width))


def render_research_section(status: ResearchStatus | None, width: int, *, collapsed: bool = False, selected_index: int = 0, focused: bool = True) -> list[tuple[str, str]]:
    """Render collapsible Research section strictly ordered Forge, Rhodes, Index, Hillclimb."""
    entries = _ordered_entries(status)
    if width <= 0 or not entries: return []
    rows = [("brand" if focused else "side", _fit_ellipsis(f"{COLLAPSED if collapsed else '⌄'} Research", width))]
    if collapsed: return rows
    clamped = max(0, min(len(entries) - 1, selected_index))
    return [*rows, *(("selection" if (i == clamped and focused) else "detail", _fit_ellipsis(_tree_prefix(i, len(entries), i == clamped) + e.label, width)) for i, e in enumerate(entries))]


def render_experiments_rows(
    projection: ExperimentsDisclosureProjection | None, width: int, *, selected_id: str | None = None,
    cursor: EvidenceCursor | None = None, detail: Mapping[str, Any] | None = None, replay_status: str | None = None, focused: bool = True, controls: bool = True,
) -> list[tuple[str, str]]:
    """Render Rhodes experiment rows or an opened experiment detail view."""
    if width <= 0 or projection is None or not projection.enabled: return []
    if detail is not None:
        from .terminal_trials import EvidenceCursor
        from .terminal_trials import render_rhodes_detail as _render_rhodes_detail

        return _render_rhodes_detail(detail, width, cursor=cursor or EvidenceCursor(), replay_status=replay_status, controls=controls)
    if not projection.rows: return [("muted", _fit_ellipsis("  No experiments", width))]
    return [
        (_trial_style(item.state, selected=(item.id == selected_id), focused=focused),
         _format_aligned_row(_tree_prefix(idx, len(projection.rows), item.id == selected_id),
                             f"{item.id}{item.answers_from.said} · {item.finished}/{item.total}" + (f" · {round(item.score * 100)}%" if item.score is not None else ""), item.state_label, width))
        for idx, item in enumerate(projection.rows)
    ]


def _fetch_snapshot(workspace: Path, environ: Mapping[str, str] | None, hillclimb_enabled: bool, read_only: bool) -> tuple[ResearchStatus, ExperimentsDisclosureProjection]:
    client = ResearchLiteClient(workspace, environ=environ, read_only=read_only)
    status = client.status(hillclimb_enabled=hillclimb_enabled)
    return status, (client.experiments_projection() if "rhodes" in status.enabled else ExperimentsDisclosureProjection(enabled=False, rows=()))


def _same_row(before: list[Any], cursor: int, after: list[Any]) -> int:
    """The row the cursor stood on, wherever it moved to; the nearest one when it is gone."""
    if 0 <= cursor < len(before) and before[cursor] in after: return after.index(before[cursor])
    return max(0, min(cursor, len(after) - 1))


@dataclass(frozen=True, slots=True)
class _TrialRead:
    identity: str
    detail: dict[str, Any]


_Listed = tuple[list[dict[str, Any]], ExperimentsDisclosureProjection | None] | _TrialRead


def _fetch_list(
    workspace: Path, environ: Mapping[str, str] | None, surface: str, read_only: bool, trial: str | None,
) -> _Listed:
    client = ResearchLiteClient(workspace, environ=environ, read_only=read_only)
    match surface:
        case "trace":
            assert trial
            return _TrialRead(trial, client.rhodes_export(trial))
        case "forge": return client.forge_list(), None
        case "index": return client.index_list(), None
        case _: return [], client.experiments_projection()


class ResearchPane:
    """Stateful TUI controller for the Research sidebar section and Experiments disclosure."""

    def __init__(self, workspace: Path | None, *, environ: Mapping[str, str] | None = None, hillclimb_enabled: bool = False, read_only: bool = False) -> None:
        self.read_only = read_only  # A viewer's terminal. Its plugins stay as they are.
        self.workspace, self._environ, self.hillclimb_enabled = workspace, (dict(environ) if environ is not None else None), hillclimb_enabled
        self.status: ResearchStatus | None = None
        self.experiments = ExperimentsDisclosureProjection(enabled=False, rows=())
        self.is_open = self.focused = self.collapsed = self.forge_show_history = self.forge_show_graph = self.index_searched = self.index_searching = False
        self.active_surface: str | None = None
        self.selected_entry = self.offset = self.forge_index = self.forge_history_index = self.rhodes_index = self.index_index = 0
        self.notice = self.index_query_buf = self.index_failure = ""
        self._refresh_at, self._snapshot_key, self._pending = 0.0, None, None
        self._evidence: EvidenceCursor | None = None
        self._evidence_path: Path | None = None
        self.composing = False
        self._follow_evidence = False
        self._snapshot_stale = False
        self._list_stale = ""
        self._list_at, self._list_pending = 0.0, None  # type: float, tuple[str, Future[_Listed]] | None
        self.forge_records: list[dict[str, Any]] = []
        self.forge_graph: list[dict[str, Any]] = []
        self.forge_detail: ForgeInspection | None = None
        self._selected_trial: str | None = None
        self._mismatches: dict[str, str] = {}
        self._detail_stale = ""
        self._revision = self._poll_revision = self._list_revision = 0
        self.rhodes_detail: dict[str, Any] | None = None
        self.rhodes_replay_status: str | None = None
        self.index_session, self.index_sources = IndexSearchSession(), []
        self._index_ask: IndexAskView | None = None
        self.index_typing_question, self.index_line = False, 0

    @property
    def evidence(self) -> EvidenceCursor:
        if self._evidence is None:
            from .terminal_trials import EvidenceCursor

            self._evidence = EvidenceCursor(path=self._evidence_path)
        return self._evidence

    @evidence.setter
    def evidence(self, value: EvidenceCursor) -> None:
        self._evidence = value

    def bind_evidence(self, path: Path) -> None:
        """Remember the owner bookmark without constructing an unused trial view."""
        self._evidence_path = path
        if self._evidence is not None:
            self._evidence.path = path

    @property
    def index_ask(self) -> IndexAskView:
        if self._index_ask is None:
            from .terminal_index_ask import IndexAskView

            self._index_ask = IndexAskView()
        return self._index_ask

    @index_ask.setter
    def index_ask(self, value: IndexAskView) -> None:
        self._index_ask = value

    def leave_index(self) -> None:
        if self._index_ask is not None:
            self._index_ask.leave()

    def _client(self) -> ResearchLiteClient:
        if self.workspace is None: raise ResearchLiteError("workspace_required")
        return ResearchLiteClient(self.workspace, environ=os.environ if self._environ is None else self._environ, read_only=self.read_only)

    def entries(self) -> tuple[ResearchSidebarEntry, ...]: return _ordered_entries(self.status)
    def has_entries(self) -> bool: return bool(self.entries())
    def has_experiments(self) -> bool: return self.experiments.enabled
    def is_typing_query(self) -> bool: return self.is_open and self.active_surface == "index" and self.index_searching
    def open_experiments(self) -> None: self.open("experiments")
    def close(self) -> None:
        self._revision += 1
        self.is_open = self.focused = self.index_searching = False
        self.offset = 0
    def toggle_collapsed(self) -> bool: self.collapsed = not self.collapsed; return self.collapsed

    def set_hillclimb_enabled(self, enabled: bool) -> None:
        if enabled != self.hillclimb_enabled: self.hillclimb_enabled, self._refresh_at = enabled, 0.0

    def position(self) -> dict[str, object] | None:
        """Store only navigation in the named view. Opening a view never issues a trial action."""
        if not self._selected_trial:
            return None
        target = self.evidence.selected
        step = target[1] if target and target[0] == self._selected_trial else None
        return {"trial": self._selected_trial, "rollout": step}

    def restore_position(self, saved: object) -> None:
        if not isinstance(saved, dict) or self.read_only:
            return
        trial, number = saved.get("trial"), saved.get("rollout")
        if not isinstance(trial, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,96}", trial):
            return
        if number is not None and (type(number) is not int or number < 1):
            return
        self._selected_trial = trial
        self.evidence.selected = (trial, number) if number is not None else None

    def _replace_trials(self, experiments: ExperimentsDisclosureProjection) -> None:
        ids = [row.id for row in experiments.rows]
        if self._selected_trial is None and ids and self._listed_surface() == "rhodes":
            # Background snapshots before first open have no user selection.
            self._selected_trial = ids[0]
        if self._selected_trial is None:
            self.rhodes_index = _same_row([r.id for r in self.experiments.rows], self.rhodes_index, ids)
        else:
            # An absent selection must not silently move to its former neighbour.
            self.rhodes_index = ids.index(self._selected_trial) if ids.count(self._selected_trial) == 1 else -1
        self.experiments = experiments

    def _apply_snapshot(self, status: ResearchStatus, experiments: ExperimentsDisclosureProjection) -> bool:
        self._replace_trials(experiments)
        self.status = status
        entries = self.entries()
        self.selected_entry = max(0, min(len(entries) - 1, self.selected_entry)) if entries else 0
        key = (status.installed, status.enabled, experiments.enabled, tuple((r.id, r.state, r.finished, r.total, r.score) for r in experiments.rows))
        changed, self._snapshot_key = (key != self._snapshot_key or self._snapshot_stale), key
        self._snapshot_stale = False
        return changed

    def refresh_sync(self) -> bool:
        if self.workspace is None: return False
        try: return self._apply_snapshot(*_fetch_snapshot(self.workspace, os.environ if self._environ is None else self._environ, self.hillclimb_enabled, self.read_only))
        except (ResearchLiteError, OSError, ValueError):
            self._snapshot_stale = True
            return False
    def poll(self, submit: Callable[..., Future[Any]], now: float) -> bool:
        changed = self._index_ask is not None and self._index_ask.poll(
            submit, self.workspace, os.environ if self._environ is None else self._environ
        )
        if self._pending is not None and self._pending.done():
            # Do not paint an older snapshot over a fresh synchronous action.
            if self._poll_revision == self._revision:
                try:
                    changed |= self._apply_snapshot(*self._pending.result())
                except (ResearchLiteError, OSError, ValueError):
                    changed |= not self._snapshot_stale
                    self._snapshot_stale = True
                self._refresh_at = now + _REFRESH_SECONDS
            self._pending = None
        if self._pending is None and now >= self._refresh_at and self.workspace is not None:
            self._poll_revision = self._revision
            env = dict(os.environ if self._environ is None else self._environ)
            self._pending = submit(_fetch_snapshot, self.workspace, env, self.hillclimb_enabled, self.read_only)
        return self._poll_list(submit, now) or changed

    def _listed_surface(self) -> str | None:
        """Use one foreground read at a time. Only the displayed trial needs its full trace."""
        match self.active_surface:
            case "forge" if self.is_open and self.forge_detail is None: return "forge"
            case "rhodes" | "experiments" if self.is_open:
                if self.rhodes_detail is None:
                    return "rhodes"
                return "trace" if self._selected_trial else None
            case "index" if self.is_open: return "index"
            case _: return None

    def _poll_list(self, submit: Callable[..., Future[Any]], now: float) -> bool:
        surface, changed = self._listed_surface(), False
        if self._list_pending is not None and self._list_pending[1].done():
            (read, answer), self._list_pending = self._list_pending, None
            if read == surface and self._list_revision == self._revision:
                changed = self._take_list(read, answer)
                self._list_at = now + _LIST_SECONDS
        if surface is not None and self._list_pending is None and now >= self._list_at and self.workspace is not None:
            env = dict(os.environ if self._environ is None else self._environ)
            self._list_revision = self._revision
            self._list_pending = surface, submit(
                _fetch_list, self.workspace, env, surface, self.read_only, self._selected_trial,
            )
        return changed

    def _take_list(self, surface: str, answer: Future[_Listed]) -> bool:
        """Retain a failed read's last view but retire its authority to issue controls."""
        try:
            result = answer.result()
        except (ResearchLiteError, OSError, ValueError) as exc:
            reason = exc.code if isinstance(exc, ResearchLiteError) else "read_failed"
            if surface == "trace":
                changed = not self._detail_stale
                self._stale_detail(reason)
                return changed
            stale = f"Stale · {research_status_label(reason)}"
            changed, self._list_stale = self._list_stale != stale, stale
            return changed
        if isinstance(result, _TrialRead):
            if result.identity != self._selected_trial:
                return False
            if result.detail == self.rhodes_detail and not self._detail_stale:
                return False
            if self._accept_detail(result.identity, result.detail):
                self._revision += 1
            return True
        changed = self._apply_list(surface, *result) or bool(self._list_stale)
        self._list_stale = ""
        return changed

    def _apply_list(self, surface: str, rows: list[dict[str, Any]], experiments: ExperimentsDisclosureProjection | None) -> bool:
        if experiments is not None:
            changed = experiments != self.experiments
            self._replace_trials(experiments)
        elif surface == "forge":
            changed = rows != self.forge_records
            self.forge_index = _same_row([r.get("id") for r in self.forge_records], self.forge_index, [r.get("id") for r in rows])
            self.forge_records = rows
        else:
            sources = [str(r["path"]) for r in rows if "path" in r]
            changed, self.index_sources = sources != self.index_sources, sources
        return changed

    def wait_ms(self, now: float) -> int | None:
        if self.workspace is None or (not self.has_entries() and not self.is_open): return None
        due = [self._refresh_at] if self._pending is None else []
        if self._list_pending is None and self._listed_surface() is not None: due.append(self._list_at)
        return max(0, round((min(due) - now) * 1000)) if due else None

    def open(self, surface: str | None = None) -> None:
        self.is_open, self.focused, self.offset, self.notice = True, True, 0, ""
        if self.status is None: self.refresh_sync()
        if surface is not None: self._open_surface(surface)

    def toggle_open(self) -> bool:
        if self.is_open: self.close()
        else:
            self.refresh_sync()
            self.open()
            if self.rhodes_detail is not None:
                trial = self.rhodes_detail.get("trial", self.rhodes_detail)
                self.open_rhodes_trial(str(trial.get("id", "")))
        return self.is_open

    def title(self, *, width: int | None = None) -> str:
        base = _TITLES.get(self.active_surface or "", "Research")
        if self.rhodes_detail and self.active_surface in ("rhodes", "experiments"):
            if self._detail_stale:
                base = "Stale"
            elif self.rhodes_replay_status and self.rhodes_replay_status.startswith("Replay mismatch"):
                base = "Replay mismatch"
            elif self.evidence.selected and self.evidence.index >= 0:
                rollout = f"Rollout {self.evidence.selected[1]}"
                full = f"{base} · {rollout}"
                base = full if width is None or cell_width(full + " · Esc back") <= width else rollout
        cand = f"{base} · {'Esc stop' if self.index_ask.visible and self.index_ask.busy else 'Esc back' if self.active_surface else 'j/k · Enter open'}"
        return cand if width is None or cell_width(cand) <= width else _fit_ellipsis(base, width)

    def progress(self, width: int, room: int):
        if self.is_open or not self.experiments.enabled:
            return []
        from .terminal_trials import progress_lines

        return progress_lines(self.experiments, width=width, room=room, stale=self._snapshot_stale)

    def composer_disclosure_row(self, width: int, *, automations_summary: str = "", automations_open: bool = False) -> tuple[str, str] | None:
        if self.experiments.enabled and self._snapshot_stale:
            return "task-failed", _fit_ellipsis("Experiments · stale", width)
        if self.experiments.enabled and not automations_summary and self.experiments.rows:
            failed = sum(row.state == "failed" for row in self.experiments.rows)
            active = sum(row.active for row in self.experiments.rows)
            if failed or active:
                label = f"{active} active" + (f" · {failed} failed" if failed else "")
                title = "F5 Experiments" if width >= len(label) + 15 else "F5"
                return "side", _format_aligned_row("", title, label, width)
        return render_composer_disclosure_row(width, automations_summary=automations_summary, automations_open=automations_open,
                                              experiments=self.experiments, experiments_open=self.is_open and self.active_surface == "experiments")

    def _open_surface(self, surface: str) -> None:
        self._revision += 1
        self.active_surface, self.offset, self.notice, self._list_stale = surface, 0, "", ""
        try:
            if surface == "forge":
                self.forge_detail, self.forge_show_history, self.forge_show_graph, self.forge_index = None, False, False, 0
                self.forge_records = self._client().forge_list()
            elif surface in ("rhodes", "experiments"):
                self.rhodes_detail, self.rhodes_replay_status = None, None
                self._detail_stale = ""
                self._replace_trials(self._client().experiments_projection())
            elif surface == "index":
                self.index_searching, self.index_failure = False, ""
                self.index_sources = [str(r["path"]) for r in self._client().index_list() if "path" in r]
                self._sync_index_cursor()
        except ResearchLiteError as exc: self.notice = exc.status_label

    def open_forge_record(self, record_id: str, revision: int | None = None) -> ForgeInspection | None:
        try:
            self.forge_detail, self.forge_show_history, self.forge_show_graph, self.offset, self.notice = self._client().forge_inspect(record_id, revision), False, False, 0, ""
            return self.forge_detail
        except ResearchLiteError as exc: self.notice = exc.status_label; return None

    @property
    def showing_trial(self) -> bool:
        return self.is_open and self.active_surface in ("rhodes", "experiments") and self.rhodes_detail is not None

    def _controls_visible(self) -> bool:
        return self.showing_trial and self.focused and self.rhodes_index >= 0 and not (
            self.read_only or self.composing or self._detail_stale or self._snapshot_stale or self._list_stale
        )

    def _can_control(self, trial: str) -> bool:
        rows = self._rhodes_rows()
        return (self._controls_visible() and self.rhodes_index < len(rows)
                and rows[self.rhodes_index].id == self._selected_trial == trial)

    def _stale_detail(self, reason: str) -> None:
        self._revision += 1
        self._detail_stale = self.notice = f"Stale · {research_status_label(reason)}"
        if self.rhodes_replay_status and self.rhodes_replay_status.startswith("Replay verified"):
            self.rhodes_replay_status = "Replay unverified"
        self.offset = 0

    def _accept_detail(self, trial_id: str, detail: dict[str, Any]) -> bool:
        trial = detail.get("trial", detail)
        if not isinstance(trial, Mapping) or not trial_id or trial.get("id") != trial_id:
            self._stale_detail("trial_identity_mismatch")
            return False
        try:
            current = ExperimentRow.read(trial)
        except (TypeError, ValueError, OverflowError):
            self._stale_detail("invalid_progress")
            return False
        from .terminal_trials import rollouts, trace_summary

        previous = self.rhodes_detail
        self.rhodes_detail, self._selected_trial, self._detail_stale = detail, trial_id, ""
        self.notice = self.evidence.restore(trial_id, rollouts(detail), str(trial.get("hash", "")))
        if self._mismatches.get(trial_id) == self.evidence.trial_hash:
            self.rhodes_replay_status = "Replay mismatch"
        elif previous != detail:
            self.rhodes_replay_status = None
        if previous and previous != detail:
            steps = rollouts(detail)
            style, summary = trace_summary(trial, steps)
            pin = self.evidence.status(trial_id, steps)
            if style == "task-failed" or pin.startswith(("Changed", "Missing")):
                self.offset, self._follow_evidence = 0, False
                self.notice = summary if style == "task-failed" else pin
        # A completed cancellation must not reappear as running in the list.
        if self.experiments.enabled:
            rows = tuple(current if row.id == trial_id else row for row in self.experiments.rows)
            self._replace_trials(ExperimentsDisclosureProjection(True, rows))
        return True

    def open_rhodes_trial(self, trial_id: str) -> dict[str, Any] | None:
        self._revision += 1
        self.offset = 0
        if self._selected_trial != trial_id:
            self.rhodes_detail, self.rhodes_replay_status = None, None
        try:
            detail = self._client().rhodes_export(trial_id)
        except ResearchLiteError as exc:
            self._stale_detail(exc.code)
            return None
        return detail if self._accept_detail(trial_id, detail) else None

    def verify_replay(self) -> str:
        if self.rhodes_detail is None:
            return ""
        trial = self.rhodes_detail.get("trial", self.rhodes_detail)
        trial_id = trial.get("id")
        if not trial_id:
            return ""
        self._revision += 1
        self.offset, self._follow_evidence = 0, False
        expected = self.evidence.trial_hash
        try:
            reply = self._client().rhodes_replay(trial_id)
        except ResearchLiteError as exc:
            if exc.code == "orchestra_diverged":
                self._mismatches[trial_id] = expected
            mismatch = self._mismatches.get(trial_id) == expected
            self.rhodes_replay_status = self.notice = "Replay mismatch" if mismatch else exc.status_label
            return self.notice
        detail = self.open_rhodes_trial(trial_id)
        if detail is None:
            return self.notice
        from .terminal_trials import replay_matches, rollouts, trace_summary

        current = detail.get("trial", detail)
        same = expected == self.evidence.trial_hash
        steps = rollouts(detail)
        consistent = trace_summary(current, steps)[0] == "detail"
        if same and reply.get("parity") is False:
            self._mismatches[trial_id] = expected
        verdict = "Replay unverified"
        if same and consistent and replay_matches(current, detail.get("orchestra"), reply):
            self._mismatches.pop(trial_id, None)
            verdict = f"Replay verified · {reply['decision'].capitalize()} · #{reply['sequence']}"
        elif self._mismatches.get(trial_id) == self.evidence.trial_hash:
            verdict = "Replay mismatch"
        self.rhodes_replay_status = self.notice = verdict
        return self.notice

    def run_index_search(self, query: str, source: str | None = None) -> tuple[IndexHit, ...]:
        if not (cleaned := query.strip()): return ()
        try: result = self._client().index_search(cleaned, source=source)
        except ResearchLiteError as exc:
            self.index_session.record_failure(cleaned)
            self.index_searched, self.index_failure, self.notice = False, exc.status_label, exc.status_label; return ()
        self.index_session.record_search(result)
        self.index_searched, self.index_searching, self.index_query_buf, self.index_failure, self.notice = True, False, cleaned, "", ""
        self._sync_index_cursor(); return result.hits

    def ask(self, request: AskFiles) -> str:
        """Open the Index panel on a new question; `poll` sends it."""
        self.open("index")
        self.index_session.back_to_results()
        return self.index_ask.start(request)

    def _open_index_hit(self, ref: str, sha: str, offset: int | None = None, line: int = 0, hit: IndexHit | None = None) -> ResearchActionOutcome:
        """Open the exact revision that was found, at the passage that matched."""
        try:
            client = self._client()
            opened = open_hit(client, hit, self.index_session) if hit else client.index_open(ref, sha, offset=offset)
            self.index_session.record_open(ref, opened); self.offset, self.index_line, self.notice = 0, line, ""
        except ResearchLiteError as exc: self.notice = exc.status_label
        return ResearchActionOutcome(handled=True, notice=self.notice)

    def _sync_index_cursor(self) -> None:
        hits = self.index_session.hits
        if not hits: self.index_index = 0; return
        for idx, hit in enumerate(hits):
            if hit.ref == self.index_session.selected_ref: self.index_index = idx; return
        self.index_index, self.index_session.selected_ref = 0, hits[0].ref

    def _back_to_hits(self) -> None:
        """Show the results again. The file may have changed meanwhile, and its excerpt is on screen."""
        self.index_session.back_to_results(); self._sync_index_cursor(); self.offset = 0
        shown = next((h for h in self.index_session.hits if h.ref == self.index_session.selected_ref), None)
        if shown is None or shown.ref in self.index_session.stale: return
        try: self.index_session.checked(shown.ref, open_hit(self._client(), shown, self.index_session).state)
        except ResearchLiteError as exc: self.notice = exc.status_label

    def back(self) -> ResearchActionOutcome:
        self._revision += 1
        s = self.active_surface
        if s == "forge":
            if self.forge_show_graph: self.forge_show_graph = False
            elif self.forge_show_history: self.forge_show_history = False
            elif self.forge_detail is not None: self.forge_detail, self.offset = None, 0
            else: self.active_surface = None
            return ResearchActionOutcome(handled=True)
        if s in ("rhodes", "experiments"):
            if self.rhodes_detail is not None: self.rhodes_detail, self.rhodes_replay_status, self.offset = None, None, 0; return ResearchActionOutcome(handled=True)
            self.active_surface = None
            if s == "experiments": self.close(); return ResearchActionOutcome(handled=True, close_panel=True)
            return ResearchActionOutcome(handled=True)
        if s == "index":
            if self.index_searching: self.index_searching = False
            elif self.index_session.opened is not None: self._back_to_hits()
            elif self.index_ask.visible and self.index_ask.busy: self.index_ask.stop()
            elif self.index_ask.visible: self.index_ask.visible, self.offset = False, 0
            else: self.active_surface = None
            return ResearchActionOutcome(handled=True)
        if s is not None: self.active_surface = None; return ResearchActionOutcome(handled=True)
        self.close(); return ResearchActionOutcome(handled=True, close_panel=True)

    def handle_key(self, key: int | str) -> ResearchActionOutcome:
        if self.index_searching: return self._handle_index_query_key(key)
        if key in _ESC: return self.back()
        if self.active_surface is None: return self._handle_root_key(key)
        if self.active_surface == "forge": return self._handle_forge_key(key)
        if self.active_surface in ("rhodes", "experiments"): return self._handle_rhodes_key(key)
        if self.active_surface == "index": return self._handle_index_key(key)
        return ResearchActionOutcome(handled=False)

    def _handle_root_key(self, key: int | str) -> ResearchActionOutcome:
        entries = self.entries()
        if key in ("c", " "): self.toggle_collapsed(); return ResearchActionOutcome(handled=True)
        if not self.collapsed and (nxt := _step(self.selected_entry, len(entries), key)) is not None:
            self.selected_entry = nxt; return ResearchActionOutcome(handled=True)
        if key in _ENTER:
            if self.collapsed: self.collapsed = False; return ResearchActionOutcome(handled=True)
            if entries:
                chosen = entries[max(0, min(len(entries) - 1, self.selected_entry))].id
                self._open_surface(chosen)
                return ResearchActionOutcome(handled=True, opened_surface=chosen, notice=self.notice)
            return ResearchActionOutcome(handled=True)
        return ResearchActionOutcome(handled=False)

    def _handle_forge_key(self, key: int | str) -> ResearchActionOutcome:
        if key == "g":
            try: self.forge_graph, self.forge_show_graph, self.forge_show_history = self._client().forge_graph(), True, False
            except ResearchLiteError as exc: self.notice = exc.status_label
            return ResearchActionOutcome(handled=True, notice=self.notice)
        if self.forge_show_graph: return self._scroll(key)
        if self.forge_show_history and self.forge_detail is not None:
            hist = self.forge_detail.history
            if (nxt := _step(self.forge_history_index, len(hist), key)) is not None: self.forge_history_index = nxt; return ResearchActionOutcome(handled=True)
            if key in _ENTER and hist: self.open_forge_record(self.forge_detail.record_id, int(hist[self.forge_history_index]["revision"])); return ResearchActionOutcome(handled=True, notice=self.notice)
            return ResearchActionOutcome(handled=False)
        if self.forge_detail is not None:
            if key == "h": self.forge_show_history, self.forge_history_index = True, 0; return ResearchActionOutcome(handled=True)
            return self._scroll(key)
        if (nxt := _step(self.forge_index, len(self.forge_records), key)) is not None: self.forge_index = nxt; return ResearchActionOutcome(handled=True)
        if key in _ENTER and self.forge_records: self.open_forge_record(str(self.forge_records[self.forge_index]["id"])); return ResearchActionOutcome(handled=True, notice=self.notice)
        return ResearchActionOutcome(handled=False)

    def _rhodes_rows(self) -> tuple[ExperimentRow, ...]:
        return self.experiments.rows if self.experiments.enabled else ()

    def _handle_rhodes_key(self, key: int | str) -> ResearchActionOutcome:
        if self.rhodes_detail is not None:
            if key in _ENTER:
                return ResearchActionOutcome(handled=True)
            if key == "v":
                return ResearchActionOutcome(handled=True, notice=self.verify_replay())
            trial = self.rhodes_detail.get("trial") if isinstance(self.rhodes_detail.get("trial"), Mapping) else self.rhodes_detail
            tid = str(trial.get("id", ""))
            if key in ("c", "[", "]", " "):
                from .terminal_trials import rollouts

                self.notice = self.evidence.navigate(key, tid, rollouts(self.rhodes_detail))
                self._follow_evidence = True
                return ResearchActionOutcome(handled=True, notice=self.notice)
            if tid and self._can_control(tid) and (key == "r" or (key == "x" and trial.get("state") == "running")):
                try:
                    client = self._client()
                    if key == "r":
                        client.rhodes_reconcile(tid)
                    else:
                        client.rhodes_cancel(tid)
                    self.open_rhodes_trial(tid)
                except ResearchLiteError as exc:
                    self._stale_detail(exc.code)
                return ResearchActionOutcome(handled=True, notice=self.notice)
            return self._scroll(key)
        rows = self._rhodes_rows()
        if (nxt := _step(self.rhodes_index, len(rows), key)) is not None:
            self.rhodes_index, self._selected_trial = nxt, rows[nxt].id
            return ResearchActionOutcome(handled=True)
        if key in _ENTER and rows:
            if not 0 <= self.rhodes_index < len(rows):
                return ResearchActionOutcome(handled=True, notice="Selected trial unavailable")
            self.open_rhodes_trial(rows[self.rhodes_index].id)
            return ResearchActionOutcome(handled=True, notice=self.notice)
        return ResearchActionOutcome(handled=False)

    def _handle_index_query_key(self, key: int | str) -> ResearchActionOutcome:
        if key in _ESC: self.index_searching = False
        elif key in _ENTER and self.index_typing_question:
            self.index_searching = False
            if question := self.index_query_buf.strip(): self.notice = self.index_ask.start(AskFiles(question, self.index_session.source))
        elif key in _ENTER:
            from .terminal_index_ask import typed_command

            if command := typed_command(self.index_query_buf):
                self.index_searching = False
                return ResearchActionOutcome(handled=True, command=command)
            self.run_index_search(self.index_query_buf, source=self.index_session.source)
        elif key in _BACKSPACE: self.index_query_buf = self.index_query_buf[:-1]
        elif isinstance(key, str) and len(key) == 1 and key.isprintable(): self.index_query_buf += key
        return ResearchActionOutcome(handled=True, notice=self.notice)

    def _handle_index_key(self, key: int | str) -> ResearchActionOutcome:
        if (doc := self.index_session.opened) is not None:
            return self._open_index_hit(doc.ref, doc.sha) if key == "t" and doc.offset and doc.state is EvidenceState.VERIFIED else self._scroll(key)
        if key == "/":
            self.index_searching, self.index_typing_question, self.index_query_buf, self.index_ask.visible = True, False, "", False
            return ResearchActionOutcome(handled=True)
        if key == "a":
            if self.index_ask.busy: self.index_ask.visible = True
            else: self.index_searching, self.index_typing_question, self.index_query_buf = True, True, ""
            return ResearchActionOutcome(handled=True)
        if self.index_ask.visible:
            cited = self.index_ask.citations
            if (nxt := _step(self.index_ask.selected, len(cited), key)) is not None: self.index_ask.selected = nxt; return ResearchActionOutcome(handled=True)
            if key in _ENTER and cited: return self._open_index_hit(*(getattr(cited[self.index_ask.selected], name) for name in ("ref", "sha", "offset", "line")))
            return self._scroll(key)
        hits = self.index_session.hits
        if (nxt := _step(self.index_index, len(hits), key)) is not None: self.index_index, self.index_session.selected_ref = nxt, hits[nxt].ref; return ResearchActionOutcome(handled=True)
        if key in _ENTER and hits:
            hit = hits[max(0, min(len(hits) - 1, self.index_index))]
            return self._open_index_hit(hit.ref, hit.sha, hit.offset, hit.line, hit)
        return ResearchActionOutcome(handled=False)

    @property
    def reading(self) -> bool:
        """An open record, trial, page or graph scrolls; everything else is a list with a selected row."""
        match self.active_surface:
            case "forge": return self.forge_show_graph or (self.forge_detail is not None and not self.forge_show_history)
            case "rhodes" | "experiments": return self.rhodes_detail is not None
            case "index": return self.index_session.opened is not None
            case _: return False

    def _scroll(self, key: int | str) -> ResearchActionOutcome:
        if key in _DOWN: self.offset += 1; return ResearchActionOutcome(handled=True)
        if key in _UP: self.offset = max(0, self.offset - 1); return ResearchActionOutcome(handled=True)
        return ResearchActionOutcome(handled=False)

    def rows(self, width: int, *, focused: bool | None = None) -> list[tuple[str, str]]:
        if width <= 0: return []
        shown = self._surface_rows(width, foc=self.focused if focused is None else focused)
        if self._follow_evidence and self.rhodes_detail is not None:
            self.offset = max(0, next((i for i, (style, _) in enumerate(shown) if style == "selection"), 1) - 1)
            self._follow_evidence = False
        if self._list_stale and self._listed_surface() not in (None, "trace"):
            shown.append(("muted", _fit_ellipsis(self._list_stale, width)))
        return shown

    def _surface_rows(self, width: int, *, foc: bool) -> list[tuple[str, str]]:
        if self.is_open and self.active_surface is None and not self.has_entries():
            return [("muted", _fit_ellipsis("No research tool is on", width)), ("muted", _fit_ellipsis("/research to turn one on", width))]
        if self.active_surface is None: return render_research_section(self.status, width, collapsed=self.collapsed, selected_index=self.selected_entry, focused=foc)
        if self.active_surface == "forge": return self._render_forge(width, focused=foc)
        if self.active_surface in ("rhodes", "experiments"):
            items = self._rhodes_rows()
            sel = items[self.rhodes_index].id if 0 <= self.rhodes_index < len(items) else None
            rows = render_experiments_rows(
                ExperimentsDisclosureProjection(enabled=True, rows=items), width, selected_id=sel,
                detail=self.rhodes_detail, cursor=self.evidence, replay_status=self.rhodes_replay_status,
                focused=foc, controls=foc and self._controls_visible(),
            )
            if self.rhodes_detail is not None and self._detail_stale:
                rows.insert(0, ("task-failed", _fit_ellipsis(self._detail_stale, width)))
            elif self.rhodes_detail is None and self._selected_trial and sel is None:
                rows.insert(0, ("task-failed", _fit_ellipsis("Selected trial unavailable", width)))
            return rows
        if self.active_surface == "index": return self._render_index(width, focused=foc)
        return [("brand", _fit_ellipsis("Hillclimb", width)), ("detail", _fit_ellipsis("Hillclimb · Active", width))]

    def _render_forge(self, width: int, *, focused: bool) -> list[tuple[str, str]]:
        if self.forge_show_graph:
            rows = [("brand", _fit_ellipsis("Forge · Graph", width))]
            if not self.forge_graph: return [*rows, ("muted", _fit_ellipsis("  No links", width))]
            for node in self.forge_graph:
                links = node.get("links") if isinstance(node.get("links"), list) else []
                rows.append(("detail", _fit_ellipsis(f"  {node.get('id', '')} · {len(links)} link{'' if len(links) == 1 else 's'}", width)))
                rows.extend(("muted", _fit_ellipsis(f"    {l['relation']} {l['id']}@v{l['revision']}", width)) for l in links)
            return rows
        if self.forge_show_history and self.forge_detail is not None:
            return [("brand", _fit_ellipsis(f"History · {self.forge_detail.record_id}", width)), *(
                ("selection" if (i == self.forge_history_index and focused) else "detail",
                 _fit_ellipsis(f"{'› ' if i == self.forge_history_index else '  '}v{h['revision']} · {h['title']}", width))
                for i, h in enumerate(self.forge_detail.history))]
        if self.forge_detail is not None:
            info, rec = self.forge_detail, self.forge_detail.record
            head = str(rec["title"]) if rec is not None and "title" in rec else info.record_id
            rows = [("brand", _format_aligned_row("", head, f"v{rec['revision']}" if rec and "revision" in rec else info.record_id, width))]
            if rec is not None:
                _append_wrapped(rows, "muted", f"{code_label(rec.get('kind') or 'record')} · v{rec.get('revision', 1)}", width)
                if rec.get("body"): _append_wrapped(rows, "detail", str(rec["body"]), width)
            if info.evidence_state is not EvidenceState.NONE:
                _append_wrapped(rows, "task-done" if info.evidence_state is EvidenceState.VERIFIED else "task-failed",
                                f"Evidence · {info.evidence_state.label}" + (f" · {info.evidence_path}" if info.evidence_path else ""), width)
            for lnk in info.links: _append_wrapped(rows, "muted", f"Link · {lnk['relation']} {lnk['id']}@v{lnk['revision']}", width)
            for line in linked_from_lines(info): _append_wrapped(rows, "muted", line, width)
            if info.history: _append_wrapped(rows, "muted", "History · " + ", ".join(f"v{h['revision']}" for h in info.history), width)
            _append_wrapped(rows, "status", "h history · g graph · Esc back", width)
            return rows
        if not self.forge_records: return [("brand", _fit_ellipsis("Forge", width)), ("muted", _fit_ellipsis("  No records", width))]
        return [("brand", _fit_ellipsis("Forge", width)), *(
            ("selection" if (i == self.forge_index and focused) else "detail",
             _format_aligned_row(_tree_prefix(i, len(self.forge_records), i == self.forge_index), str(r.get("title", r.get("id", ""))), f"{code_label(r.get('kind') or 'record')} · v{r.get('revision', 1)}", width))
            for i, r in enumerate(self.forge_records))]

    def _typing(self) -> str:
        """The text being typed, after the name of what Enter does with it."""
        if self.index_typing_question: return f"Ask · {self.index_query_buf}"
        from .terminal_index_ask import typed_command

        command = typed_command(self.index_query_buf)
        return f"Run · {command}" if command else f"Search · {self.index_query_buf}"

    def _render_index(self, width: int, *, focused: bool) -> list[tuple[str, str]]:
        from . import index_target
        from .research_index_text import NO_MATCH, about_hits, exact_place, hit_details, mark, not_shown

        if self.index_session.opened is not None:
            doc = self.index_session.opened
            rows = []
            _append_wrapped(rows, "brand", exact_place(doc.ref, self.index_line), width)
            if doc.state is not EvidenceState.VERIFIED:
                for style, text in (("task-failed", doc.state.label), ("detail", not_shown(doc.state, doc.moved_to))): _append_wrapped(rows, style, text, width)
            else:
                for line in (doc.summary or doc.body or "").splitlines(): _append_wrapped(rows, "detail", line, width)
            return [*rows, ("muted", _fit_ellipsis("[t] Top of file · Esc back" if doc.offset and doc.state is EvidenceState.VERIFIED else "Esc back", width))]
        if self.index_ask.visible and not self.index_searching: return self.index_ask.rows(width, focused=focused)
        q_row = (("status", _fit_ellipsis(f"{self._typing()}█", width)) if self.index_searching
                 else ("muted", _fit_ellipsis(f"Query · {self.index_session.query} · [/] Search", width)) if self.index_session.query
                 else ("muted", _fit_ellipsis("/ search", width)))
        rows = [("brand", _fit_ellipsis("Index", width)), q_row, ("muted", _fit_ellipsis(self.index_ask.status_row(), width))]
        if self.index_searching and self.index_typing_question: return rows  # The last search says nothing about this question.
        if self.index_failure: return [*rows, ("task-failed", _fit_ellipsis(f"  Search failed · {self.index_failure}", width))]
        if self.index_searching and self.index_session.hits: _append_wrapped(rows, "detail", f"Results for “{self.index_session.query}”", width)
        if self.index_searched and not self.index_searching and not self.index_session.hits:
            for style, text in zip(("task-done", "muted"), NO_MATCH, strict=True): _append_wrapped(rows, style, text, width)
            return rows
        if note := about_hits(self.index_session.hits): _append_wrapped(rows, "muted", note, width)
        for idx, hit in enumerate(self.index_session.hits):
            sel = idx == self.index_index
            rows.append(("selection" if (sel and focused) else "detail", _format_aligned_row("› " if sel else "  ", index_target.shown_name(hit.ref), mark(hit, self.index_session.stale), width)))
        if (hits := self.index_session.hits) and (hit := hits[self.index_index]).ref not in self.index_session.stale:
            for text in hit_details(hit): _append_wrapped(rows, "muted", text, width)
        if not hits and self.index_sources:
            rows.append(("muted", _fit_ellipsis("Sources", width)))
            rows.extend(("detail", _fit_ellipsis(f"  {src}", width)) for src in self.index_sources)
        return rows
