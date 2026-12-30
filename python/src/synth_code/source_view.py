"""Read-only curses surface for scoped Rex panes and owner-only local cards."""

from __future__ import annotations

import curses
import json
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from time import monotonic, time_ns
from typing import Any
from uuid import uuid4

from . import wire
from .cells import cell_width, in_screen_cells
from .evidence_refs import EvidenceRef, EvidenceRefError, EvidenceState, check, refs_in
from .limits import LIMITS
from .live_turns import submit
from .paused_measurement import PANEL_POLL_MS, PausedMeasurements, SnapshotReader, inline
from .plugin_host import SurfaceHost
from .source_measurement import SourceMeasurement
from .source_standing import Shown, Standing
from .source_view_ansi import (
    AnsiRenderResult,
    RenderMode,
    paint_ansi_frame,
    resolve_render_mode,
    write_ansi_frame,
)
from .terminal_layout import _synchronized_update, palette
from .view import (
    InputDecoder,
    InputEventKind,
    TerminalInput,
    decode_batch,
    fit_cells,
    run_curses,
    sanitize_text,
)
from .view_inspector import Inspector, inspector
from .views import Cursor, CursorBinding, Health, pair_cursor
from .views.model import CellSpan, Style, StyledLine, line_spans

__all__ = [
    "BORDER_GLYPHS",
    "SELECTION_MARKER",
    "AnsiRenderResult",
    "Citation",
    "CitationState",
    "RenderMode",
    "RenderedSourceFrame",
    "SourceViewState",
    "apply_input",
    "apply_live",
    "header_badge",
    "load_view_state",
    "new_view_instance_id",
    "open_source_view",
    "render_ansi_frame",
    "render_frame",
    "resolve_render_mode",
    "resolve_view_instance_id",
    "save_view_state",
    "scope_selection_spans",
    "select_citation",
    "write_ansi_frame",
]

_EVIDENCE_VIEW_ID = "glyph-evidence"
_TRIAL_CHANNEL = "trial"
# The selected row's text marker, painted in the left padding cell so it never shifts or widens the
# row. Bold+reverse alone is invisible to text-only readers (screen readers, blind agents).
SELECTION_MARKER = "›"
BORDER_GLYPHS = frozenset("│╮╭╯╰┌┐└┘")
_OPEN_CORNERS = frozenset("╭╰┌└")
_CLOSE_CORNERS = frozenset("╮╯┐┘")
_OPENING_BORDERS = frozenset("│╭╰┌└")
_RULE_CHARS = frozenset("─━═ ")
# "compare with…": anchor the selected row; moving the selection then compares against it.
_COMPARE_KEY = "c"
# A trial-cursor value is the pack's ``trial-key`` (95 chars); a longer cited key never selects.
_TRIAL_KEY_CHARS = 95
_VIEW_INSTANCE_ENV = "SYNTH_CODE_VIEW_INSTANCE"
_DEGRADED_HEALTH_BADGES: dict[Health, tuple[str, str, str]] = {
    Health.STALE: ("STALE · not updating", "STALE", "warning"),
    Health.IN_DOUBT: ("IN DOUBT", "IN DOUBT", "error"),
    Health.ERROR: ("ERROR", "ERROR", "error"),
    Health.UNAVAILABLE: ("UNAVAILABLE", "UNAVAIL", "warning"),
}


class CitationState(StrEnum):
    """What opening a notice's ``hc://`` ref did; anything but SELECTED shows an explicit row."""

    SELECTED = "selected"
    NOT_SELECTABLE = "evidence_not_selectable_in_view"
    NOT_IN_NOTICE = "evidence_ref_not_in_notice"
    REF_INVALID = "evidence_ref_invalid"
    RUN_OUT_OF_SCOPE = "run_out_of_scope"
    CHANGED = EvidenceState.CHANGED.value
    RUN_EVIDENCE_UNAVAILABLE = EvidenceState.RUN_EVIDENCE_UNAVAILABLE.value
    SOURCE_TRUNCATED = EvidenceState.SOURCE_TRUNCATED.value


_CITATION_TEXT = {
    CitationState.NOT_SELECTABLE: "not selectable in this view",
    CitationState.NOT_IN_NOTICE: "the notice no longer cites this ref",
    CitationState.REF_INVALID: "the notice's citation does not parse",
    CitationState.RUN_OUT_OF_SCOPE: "cites another run than the attached one",
    CitationState.CHANGED: "evidence changed since the notice cited it",
    CitationState.RUN_EVIDENCE_UNAVAILABLE: "the run's evidence is unavailable",
    CitationState.SOURCE_TRUNCATED: "the cited evidence was truncated",
}


@dataclass(frozen=True, slots=True)
class Citation:
    """A notice's ref as last resolved: its state and the trial key it selects, if any."""

    ref: str
    state: CitationState
    key: str | None = None

    def row(self, columns: int) -> StyledLine | None:
        """The explicit row a non-selected citation shows, ``None`` once it selected its item."""
        if self.state is CitationState.SELECTED:
            return None
        # Code and reason first so a 48-column pane still reads them; the ref is shortened
        # to its source and locator (the full token stays in ``ref``).
        text = f"{self.state.value}: {_CITATION_TEXT[self.state]} · cited {_short_ref(self.ref)}"
        return StyledLine(fit_cells(text, columns), Style.WARNING)


def _short_ref(token: str) -> str:
    """``<file>#<locator>`` of a ref token, or the token itself when it does not parse."""
    try:
        ref = EvidenceRef.parse(token)
    except EvidenceRefError:
        return token
    return token[len("hc://") + len(ref.run) + 1 :].rsplit("@", 1)[0]


@dataclass(slots=True)
class SourceViewState:
    """Selection, scroll, and inspection state persisted across updates and reattach."""

    selected_key: str | None = None
    scroll_offset: int = 0
    inspecting: str | None = None
    inspect_scroll: int = 0
    selected_occurrence: int = 0
    # The row a "compare with…" pick anchored; the trial cursor then pairs it with the selection.
    compare_anchor: str | None = None
    # The notice ref last opened (verbatim ``hc://`` token); its verdict is re-derived, never saved.
    cited_ref: str | None = None
    citation: Citation | None = field(default=None, compare=False)

    def to_record(self) -> dict[str, object]:
        return {
            "selected_key": self.selected_key,
            "selected_occurrence": self.selected_occurrence,
            "scroll_offset": self.scroll_offset,
            "inspecting": self.inspecting,
            "inspect_scroll": self.inspect_scroll,
            "compare_anchor": self.compare_anchor,
            "cited_ref": self.cited_ref,
        }

    @classmethod
    def from_record(cls, raw: object) -> SourceViewState:
        if not isinstance(raw, dict):
            return cls()
        selected = raw.get("selected_key")
        occurrence = raw.get("selected_occurrence")
        inspecting = raw.get("inspecting")
        scroll = raw.get("scroll_offset")
        inspect_scroll = raw.get("inspect_scroll")
        anchor = raw.get("compare_anchor")
        cited = raw.get("cited_ref")
        return cls(
            selected_occurrence=occurrence if type(occurrence) is int and occurrence >= 0 else 0,
            selected_key=selected if isinstance(selected, str) and selected else None,
            scroll_offset=scroll if type(scroll) is int and scroll >= 0 else 0,
            inspecting=inspecting if isinstance(inspecting, str) and inspecting else None,
            inspect_scroll=inspect_scroll if type(inspect_scroll) is int and inspect_scroll >= 0 else 0,
            compare_anchor=anchor if isinstance(anchor, str) and anchor else None,
            cited_ref=cited if isinstance(cited, str) and cited else None,
        )

    def key_tuple(self) -> tuple[object, ...]:
        return (
            self.selected_key,
            self.scroll_offset,
            self.inspecting,
            self.inspect_scroll,
            self.selected_occurrence,
            self.compare_anchor,
            self.cited_ref,
            self.citation,
        )

    def trial_cursor(self) -> str | None:
        """The trial-cursor value: the selection, or ``pair_cursor(anchor, selection)``.

        The pair is sent as is (an anchor equal to the selection included), so the consuming
        view refuses a malformed pair with its own typed code instead of the viewer hiding it.
        """
        if self.selected_key is None or self.compare_anchor is None:
            return self.selected_key
        return pair_cursor(self.compare_anchor, self.selected_key)


@dataclass(frozen=True, slots=True)
class RenderedSourceFrame:
    """Pure rendered view state for one terminal frame."""

    header_text: str
    header_style: str
    visible_lines: tuple[StyledLine, ...]
    all_lines: tuple[StyledLine, ...]
    selectable_keys: tuple[str, ...]
    body_rows: int
    scroll_offset: int
    marked_row: int | None = None
    comparison: bool = False
    """Index into ``visible_lines`` of the selected row, which gets :data:`SELECTION_MARKER`."""
    frame_ir: Mapping[str, Any] | None = None
    """Optional validated ``synth.glyph-frame-ir.v1`` scene attached by the plugin renderer."""


def _clone_span_text(
    span: StyledLine, text: str, style: Style, *, strip_bg: bool = False
) -> StyledLine:
    if isinstance(span, CellSpan):
        bg_rgb = None if strip_bg else span.bg_rgb
        role = None if (strip_bg and span.role == Style.SELECTED.value) else span.role
        return CellSpan(
            text,
            style,
            fg_rgb=span.fg_rgb,
            bg_rgb=bg_rgb,
            bold=span.bold,
            dim=span.dim,
            italic=span.italic,
            underline=span.underline,
            role=role,
        )
    return StyledLine(text, style)


def _tokenize_border_runs(
    spans: tuple[StyledLine, ...],
) -> list[tuple[str, StyledLine, bool]]:
    tokens: list[tuple[str, StyledLine, bool]] = []
    for span in spans:
        buf: list[str] = []
        for ch in span.text:
            if ch in BORDER_GLYPHS:
                if buf:
                    tokens.append(("".join(buf), span, False))
                    buf.clear()
                tokens.append((ch, span, True))
            else:
                buf.append(ch)
        if buf:
            tokens.append(("".join(buf), span, False))
    return tokens


def scope_selection_spans(line: StyledLine) -> tuple[StyledLine, ...]:
    """Bound ``Style.SELECTED`` highlights strictly inside the owning column or card.

    Vertical and corner border glyphs (``│``, ``╮``, ``╭``, ``╯``, ``╰``, ``┌``,
    ``┐``, ``└``, ``┘``) never receive reverse-video selection, and once a
    selection span opens inside a column/card it terminates at the enclosing
    border so adjacent panes or tile grids never bleed.
    """
    raw = line_spans(line)
    if not any(span.style is Style.SELECTED for span in raw):
        return raw
    if not any(ch in BORDER_GLYPHS for span in raw for ch in span.text):
        return raw

    tokens = _tokenize_border_runs(raw)
    scoped: list[StyledLine] = []
    in_selection = False
    selection_closed = False
    after_open_corner = False
    seen_selected_corner = False
    vertical_borders = 0

    for index, (chunk, span, is_border) in enumerate(tokens):
        selected = span.style is Style.SELECTED
        if is_border:
            if in_selection:
                selection_closed = True
            if chunk == "│":
                vertical_borders += 1
                after_open_corner = False
            elif chunk in _OPEN_CORNERS:
                after_open_corner = True
                if selected:
                    seen_selected_corner = True
            elif chunk in _CLOSE_CORNERS:
                after_open_corner = False
                if selected and seen_selected_corner:
                    selection_closed = True
            piece = (
                StyledLine(chunk, Style.MUTED)
                if selected
                else _clone_span_text(span, chunk, span.style)
            )
        elif not selected:
            after_open_corner = False
            piece = _clone_span_text(span, chunk, span.style)
        else:
            rule_only = after_open_corner and bool(chunk) and set(chunk) <= _RULE_CHARS
            next_is_opening = (
                index + 1 < len(tokens)
                and tokens[index + 1][2]
                and tokens[index + 1][0] in _OPENING_BORDERS
            )
            outer_margin = (
                not in_selection
                and vertical_borders % 2 == 0
                and not chunk.strip()
                and next_is_opening
            )
            if rule_only:
                piece = StyledLine(chunk, Style.MUTED)
            elif selection_closed or outer_margin:
                piece = _clone_span_text(span, chunk, Style.NORMAL, strip_bg=True)
            else:
                piece = _clone_span_text(span, chunk, Style.SELECTED)
                in_selection = True
            after_open_corner = False

        if (
            scoped
            and type(scoped[-1]) is StyledLine
            and type(piece) is StyledLine
            and scoped[-1].style is piece.style
            and scoped[-1].key is None
            and piece.key is None
        ):
            scoped[-1] = StyledLine(scoped[-1].text + piece.text, piece.style)
        else:
            scoped.append(piece)

    return tuple(scoped)


def _curses_span_attr(span: StyledLine, styles: Mapping[str, int]) -> int:
    attr = styles.get(span.style.value, 0)
    if isinstance(span, CellSpan):
        if span.bold:
            attr |= curses.A_BOLD
        if span.dim:
            attr |= curses.A_DIM
        if span.italic:
            attr |= getattr(curses, "A_ITALIC", 0)
        if span.underline:
            attr |= curses.A_UNDERLINE
    return attr


def render_ansi_frame(
    frame: RenderedSourceFrame,
    width: int,
    height: int,
    *,
    mode: RenderMode | str = RenderMode.ANSI_TRUECOLOR,
    prev_buf: Any | None = None,
    theme_name: str | None = None,
    environ: Mapping[str, str] = os.environ,
    cache: dict[str, Any] | None = None,
    error: str = "",
) -> AnsiRenderResult:
    """Render a source frame using ``synth_glyph.studio`` ``paint_buffer`` and ``diff_ansi``.

    Emits DEC mode 2026 synchronized output (``\\x1b[?2026h...\\x1b[?2026l``) for
    ANSI modes, or ``""`` with ``changed_cells == 0`` on identical idle frames.
    """
    return paint_ansi_frame(
        frame,
        width,
        height,
        selection_marker=SELECTION_MARKER,
        scope_spans=scope_selection_spans,
        mode=mode,
        prev_buf=prev_buf,
        theme_name=theme_name,
        environ=environ,
        cache=cache,
        error=error,
    )


def _selected_index(keys, selected_key, occurrence):
    """Keep the same evidence key if an update removes its second appearance."""
    if selected_key is None:
        return None
    indices = [i for i, key in enumerate(keys) if key == selected_key]
    return indices[min(occurrence, len(indices) - 1)] if indices else None


def _selected_visible_row(all_lines, state, scroll, body_rows):
    index = _selected_index((line.key for line in all_lines), state.selected_key, state.selected_occurrence)
    return index - scroll if index is not None and scroll <= index < scroll + body_rows else None


def new_view_instance_id() -> str:
    """Return a unique viewer instance identifier for an independently opened pane."""
    return uuid4().hex


def resolve_view_instance_id(
    instance_id: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Reuse an explicit viewer instance identity on reconnect, or mint a distinct one."""
    if instance_id is not None:
        if not isinstance(instance_id, str) or not instance_id.strip():
            raise ValueError("View instance_id must be a non-empty string")
        return instance_id
    env = os.environ if environ is None else environ
    raw = env.get(_VIEW_INSTANCE_ENV)
    if raw and raw.strip():
        return raw
    return new_view_instance_id()


def _state_path(
    state_dir: Path,
    run: str,
    source: str,
    view_id: str,
    panel: str | None = None,
    *,
    instance_id: str | None = None,
) -> Path:
    if instance_id is not None:
        if not isinstance(instance_id, str) or not instance_id.strip():
            raise ValueError("View instance_id must be a non-empty string")
        identity = json.dumps([run, source, view_id, panel, instance_id])
    else:
        identity = f"{run}:{source}:{view_id}" if panel is None else json.dumps([run, source, view_id, panel])
    digest = sha256(identity.encode()).hexdigest()
    return state_dir / "source-views" / f"{digest}.json"


def load_view_state(
    state_dir: Path | None,
    run: str,
    source: str,
    view_id: str,
    panel: str | None = None,
    *,
    instance_id: str | None = None,
) -> SourceViewState:
    """Restore persisted selection, scroll, and inspection state on attach/reattach."""
    if state_dir is None or not run:
        return SourceViewState()
    path = _state_path(state_dir, run, source, view_id, panel, instance_id=instance_id)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return SourceViewState()
    return SourceViewState.from_record(raw)


def save_view_state(
    state_dir: Path | None,
    run: str,
    source: str,
    view_id: str,
    view_state: SourceViewState,
    panel: str | None = None,
    *,
    instance_id: str | None = None,
) -> None:
    """Atomically persist selection, scroll, and inspection state for reattach."""
    if state_dir is None or not run:
        return
    path = _state_path(state_dir, run, source, view_id, panel, instance_id=instance_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(view_state.to_record(), sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        return


def _resolve(
    notice_text: str, token: str, run: str, directory: Path, key_for: Callable[[EvidenceRef], str | None]
) -> Citation:
    try:
        wanted = EvidenceRef.parse(token)
        cited = refs_in(notice_text)
    except EvidenceRefError:
        return Citation(token, CitationState.REF_INVALID)
    if wanted not in cited:
        return Citation(token, CitationState.NOT_IN_NOTICE)
    if wanted.run != run:
        return Citation(token, CitationState.RUN_OUT_OF_SCOPE)
    evidence = check(wanted, directory)
    if evidence is not EvidenceState.CURRENT:
        return Citation(token, CitationState(evidence.value))
    key = key_for(wanted)
    if key is None or not 0 < len(key) <= _TRIAL_KEY_CHARS:
        return Citation(token, CitationState.NOT_SELECTABLE)
    return Citation(token, CitationState.SELECTED, key)


def select_citation(
    view_state: SourceViewState,
    notice_text: str,
    token: str,
    *,
    run: str,
    directory: Path,
    key_for: Callable[[EvidenceRef], str | None],
) -> Citation:
    """Open ``token`` from a notice: select the exact item it cites, or record why not.

    The ref is re-read from the journaled ``notice_text`` and its revision re-checked against
    the attached Hillclimb ``run``'s evidence ``directory`` (also after reattach: call again
    with the restored ``cited_ref``). ``key_for`` is the view's ref→row-key map (Hillclimb:
    ``experiments.cited_row_key``). Changed or unavailable evidence never selects a row.
    """
    citation = _resolve(notice_text, token, run, directory, key_for)
    view_state.cited_ref = token
    view_state.citation = citation
    if citation.key is not None:
        view_state.selected_key = citation.key
        view_state.inspecting = None
        view_state.inspect_scroll = 0
    return citation


def _short_inspect_id(value: str) -> str:
    raw = value.removeprefix("sha256:")
    cap = LIMITS.approval_hash_chars_shown
    if len(raw) <= cap:
        return raw
    return fit_cells(raw, cap) + "…"


def _settled_eval_phase(entry: object) -> str | None:
    """Return the terminal phase of a retained multi-episode eval board, if any."""
    fact = getattr(entry, "fact", None)
    if not isinstance(fact, Mapping):
        return None
    eval_board = fact.get("eval")
    if not isinstance(eval_board, Mapping):
        return None
    phase = eval_board.get("phase")
    return phase if phase in {"settled", "incomplete"} else None


def _first_fitting(candidates: tuple[str, ...], columns: int) -> str:
    for candidate in candidates:
        if cell_width(candidate) <= columns:
            return candidate
    return fit_cells(candidates[-1], columns)


def header_badge(
    view_id: str, view_state: SourceViewState, columns: int, health: Health = Health.CONNECTED,
    *, selected_episode: str | None = None, inspect_hint: bool = True,
    settled_phase: str | None = None, progress_mismatch: bool = False, shown: Shown | None = None,
) -> tuple[str, str]:
    """Return a visibly distinct header line and style for mode and source health together.

    A degraded source (STALE, IN DOUBT, ERROR, UNAVAILABLE) or suppressed progress regression
    (MISMATCH) remains visible alongside INSPECTING and COMPARE at standard and compact widths.
    """
    degraded = _DEGRADED_HEALTH_BADGES.get(health)
    finished = shown is not None and shown.standing is Standing.FINISHED
    if health is Health.STALE and shown is not None and (recorded := shown.recorded()) is not None:
        degraded = (f"STALE · {recorded}", "STALE", "warning")
    if (settled_phase == "settled" or finished) and health in (Health.STALE, Health.UNAVAILABLE):
        degraded = None
    if progress_mismatch:
        if degraded is None:
            degraded = ("MISMATCH", "MISMATCH", "warning")
        else:
            full_health, short_health, health_style = degraded
            degraded = (f"{full_health} · MISMATCH", f"{short_health} · MISMATCH", health_style)
    if view_state.inspecting is not None:
        short_id = _short_inspect_id(view_state.inspecting)
        hint = (
            (" (Esc to return)" if settled_phase is not None else " (Esc to follow)")
            if inspect_hint
            else ""
        )
        if degraded is not None:
            full_health, short_health, health_style = degraded
            text = _first_fitting(
                (
                    f"{view_id}  ·  INSPECTING · {short_id} · {full_health}{hint}",
                    f"{view_id}  ·  INSPECTING · {short_id} · {full_health}",
                    f"INSPECTING · {short_id} · {full_health}",
                    f"INSPECTING · {short_id} · {short_health}",
                    f"INSPECTING · {short_health}",
                    f"INSP · {short_health}",
                ),
                columns,
            )
            return text, health_style
        badge = f"INSPECTING · {short_id}{hint}"
        combined = f"{view_id}  ·  {badge}"
        text = combined if fit_cells(combined, columns) == combined else fit_cells(badge, columns)
        return text, "warning"
    if view_state.compare_anchor is not None:
        pair = f"{view_state.compare_anchor} vs {view_state.selected_key or '…'}"
        if degraded is not None:
            full_health, short_health, health_style = degraded
            text = _first_fitting(
                (
                    f"{view_id}  ·  COMPARE · {pair} · {full_health} (Esc to clear)",
                    f"{view_id}  ·  COMPARE · {pair} · {full_health}",
                    f"COMPARE · {pair} · {short_health}",
                    f"COMPARE · {short_health}",
                ),
                columns,
            )
            return text, health_style
        badge = f"COMPARE · {pair} (Esc to clear)"
        combined = f"{view_id}  ·  {badge}"
        text = combined if fit_cells(combined, columns) == combined else fit_cells(badge, columns)
        return text, "brand"
    if settled_phase == "settled":
        badge = "SETTLED · retained · MISMATCH" if progress_mismatch else "SETTLED · retained"
        style = "warning" if progress_mismatch else "muted"
    elif settled_phase == "incomplete":
        badge = "INCOMPLETE · retained · MISMATCH" if progress_mismatch else "INCOMPLETE · retained"
        style = "warning"
    elif degraded is not None:
        badge, _short, style = degraded
    elif finished:
        badge = "FINISHED"
        style = "muted"
    else:
        badge = "LIVE · following"
        style = "brand"
    if selected_episode is not None:
        episode = sanitize_text(selected_episode)
        selected = f"{badge} · Selected {episode}"
        compact = degraded[1] if degraded is not None and settled_phase is None else badge
        short = _short_inspect_id(episode)
        return _first_fitting((
            f"{view_id}  ·  {selected}", selected, f"{compact} · Selected {short}",
            f"{compact} · {short}", compact,
        ), columns), style
    combined = f"{view_id}  ·  {badge}"
    text = combined if fit_cells(combined, columns) == combined else fit_cells(badge, columns)
    return text, style


def _advance_scope(scoped, envelope, path):
    view = wire.obj(envelope, "view", path)
    revision = wire.integer(view, "revision", path + ".revision", low=0)
    return view if revision > scoped.get("revision", -1) else scoped


def apply_live(host: SurfaceHost, body: object, scoped):
    """Apply one live frame; an unreadable frame becomes a typed refusal row, not a crash."""
    try:
        frame = wire.obj({"frame": body}, "frame", "frame")
        kind = wire.ident(frame, "kind", "frame.kind")
        if kind == "view.changed":
            return _advance_scope(scoped, frame, "frame.view"), None
    except wire.WireError as error:
        return scoped, wire.WireRefusal(
            wire.FrameType.LIVE, error.fault, error.path, None, None
        )
    host.live(dict(frame))
    return scoped, None


def apply_input(
    view_state: SourceViewState,
    events: list[tuple[object, object]],
    selectable_keys: tuple[str, ...],
    body_rows: int,
    total_lines: int,
    *, comparison: bool = False,
) -> bool:
    """Update selection/scroll/inspection from decoded input events; return True to quit."""
    page = max(1, body_rows)
    max_scroll = max(0, total_lines - body_rows)
    for kind, key in events:
        if kind in {InputEventKind.EOF, InputEventKind.DETACH, InputEventKind.INTERRUPT} or key in (4, "q"):
            return True
        if kind == InputEventKind.ESC or key == "\x1b":
            if view_state.inspecting is not None:
                view_state.inspecting = None
                view_state.inspect_scroll = 0
            else:
                view_state.compare_anchor = None
            continue
        if kind == InputEventKind.KEY and key == _COMPARE_KEY:
            if view_state.inspecting is None:
                target = view_state.selected_key
                if target is None and selectable_keys:
                    target = selectable_keys[0]
                view_state.selected_key = target
                view_state.compare_anchor = target
            continue
        if (
            (kind == InputEventKind.KEY and key in ("\r", "\n", curses.KEY_ENTER))
            or (kind == InputEventKind.EDIT and key == "newline")
        ):
            if view_state.inspecting is None:
                target = view_state.selected_key
                if target is None and selectable_keys:
                    target = selectable_keys[0]
                if target is not None:
                    view_state.selected_key = target
                    view_state.inspecting = target
                    view_state.inspect_scroll = 0
            continue
        if (comparison and max_scroll == 0 and view_state.inspecting in selectable_keys
                and kind == InputEventKind.KEY and key in (curses.KEY_UP, curses.KEY_DOWN)):
            current = selectable_keys.index(view_state.inspecting)
            index = max(0, min(len(selectable_keys) - 1, current + (1 if key == curses.KEY_DOWN else -1)))
            view_state.inspecting = view_state.selected_key = selectable_keys[index]
            continue
        if kind == InputEventKind.KEY and key in (curses.KEY_UP, curses.KEY_DOWN):
            delta = 1 if key == curses.KEY_DOWN else -1
            if view_state.inspecting is not None:
                view_state.inspect_scroll = max(0, min(max_scroll, view_state.inspect_scroll + delta))
            elif selectable_keys:
                current = _selected_index(selectable_keys, view_state.selected_key, view_state.selected_occurrence)
                if current is None:
                    target = 0 if delta == 1 else len(selectable_keys) - 1
                else:
                    target = max(0, min(len(selectable_keys) - 1, current + delta))
                view_state.selected_key = selectable_keys[target]
                view_state.selected_occurrence = selectable_keys[:target].count(view_state.selected_key)
            else:
                view_state.scroll_offset = max(0, min(max_scroll, view_state.scroll_offset + delta))
            continue
        if (kind == InputEventKind.KEY and key == curses.KEY_PPAGE) or kind == InputEventKind.WHEEL_UP:
            if view_state.inspecting is not None:
                view_state.inspect_scroll = max(0, view_state.inspect_scroll - page)
            else:
                view_state.scroll_offset = max(0, view_state.scroll_offset - page)
            continue
        if (kind == InputEventKind.KEY and key == curses.KEY_NPAGE) or kind == InputEventKind.WHEEL_DOWN:
            if view_state.inspecting is not None:
                view_state.inspect_scroll = min(max_scroll, view_state.inspect_scroll + page)
            else:
                view_state.scroll_offset = min(max_scroll, view_state.scroll_offset + page)
            continue
    return False


def _has_evidence_view(host: SurfaceHost, source: str) -> bool:
    entry = host.sources.get(source)
    if entry is None:
        return False
    return any(view.id == _EVIDENCE_VIEW_ID for view in entry.pack.manifest.views)


def _opener(host: SurfaceHost, source: str, view_id: str) -> Inspector | None:
    """The view that shows a chosen row of ``view_id``, as its package declares it."""
    entry = host.sources.get(source)
    return None if entry is None else inspector(entry.pack.manifest, view_id)


def _consumes(host: SurfaceHost, source: str, view_id: str, channel: str) -> bool:
    """Whether ``view_id`` consumes ``channel``: only a consumer is handed a compare pair."""
    entry = host.sources.get(source)
    if entry is None:
        return False
    return any(view.id == view_id and channel in view.consumes for view in entry.pack.manifest.views)


def render_frame(
    host: SurfaceHost,
    source: str,
    view_id: str,
    scoped: dict,
    height: int,
    width: int,
    view_state: SourceViewState | None = None,
    panel: str | None = None,
    *, inspect_hint: bool = True,
) -> RenderedSourceFrame:
    """Compute header, visible scrolled lines, and selectable row keys for one frame."""
    mounts = [
        mount for mount in scoped.get("mounts", ())
        if mount.get("source_id") == source and mount.get("view_id") == view_id
    ]
    if panel is not None:
        mounts = [m for m in mounts if m.get("id") == panel]
    if (panel is not None and not mounts) or (len(mounts) > 1 and any(m.get("comparison") for m in mounts)):
        columns = max(0, width - 3)
        text = "Panel unavailable" if not mounts else "Panel selection required"
        rows = tuple(StyledLine(fit_cells(str(m["id"]), columns)) for m in mounts)
        return RenderedSourceFrame(fit_cells(text, columns), "warning", rows[:max(0, height-2)],
                                   rows, (), max(0, height-2), 0)
    cursor = next((mount["consumes"] for mount in mounts if mount.get("consumes")), None)
    full_rows = next(
        (mount["full_rows"] for mount in mounts if mount.get("full_rows") is not None), None
    )
    binding = CursorBinding(cursor["channel"]) if cursor is not None else None
    cursor_map = dict(scoped.get("cursors", {}))
    state = SourceViewState() if view_state is None else view_state
    columns = max(0, width - 3)
    body_rows = max(0, height - 2)

    render_view_id = view_id
    effective_full_rows = full_rows
    render_rows = body_rows

    if state.inspecting is not None:
        if _has_evidence_view(host, source):
            render_view_id = _EVIDENCE_VIEW_ID
            binding = CursorBinding(_TRIAL_CHANNEL)
            cursor_map[_TRIAL_CHANNEL] = state.inspecting
        elif (opener := _opener(host, source, view_id)) is not None:
            render_view_id = opener.view
            binding = CursorBinding(opener.channel)
            cursor_map[opener.channel] = state.inspecting
        else:
            channel = binding.channel if binding is not None else _TRIAL_CHANNEL
            binding = CursorBinding(channel)
            cursor_map[channel] = state.inspecting
        render_rows = max(body_rows, LIMITS.plugin_host_pins_max)
        effective_full_rows = render_rows
    elif view_state is not None:
        # An evidence view's visible selection points at a row in the index.
        # Only explicit inspection sends that local selection to the renderer.
        if state.selected_key is not None and view_id != _EVIDENCE_VIEW_ID:
            channel = binding.channel if binding is not None else _TRIAL_CHANNEL
            binding = CursorBinding(channel)
            # The selecting view keeps its own row key (its highlight); a consuming view such as
            # case compare gets the compare pair when an anchor is set.
            cursor_map[channel] = (
                state.trial_cursor()
                if _consumes(host, source, view_id, channel)
                else state.selected_key
            )
        if view_id != "glyph-job":
            render_rows = max(body_rows, LIMITS.plugin_host_pins_max)
        elif full_rows is not None:
            render_rows = max(body_rows, full_rows)

    comparison = len(mounts) == 1 and bool(mounts[0].get("comparison"))
    if comparison and effective_full_rows is None:
        # Dedicated comparisons scroll. A compact tile budget can fit the
        # headings alone, leaving no episode for the selection cursor.
        render_rows = max(render_rows, LIMITS.plugin_host_pins_max)
        effective_full_rows = render_rows
    criterion = mounts[0].get("review_criterion") if len(mounts) == 1 else None
    cursors = tuple(Cursor(channel, key) for channel, key in cursor_map.items())
    rendered_slot = host.single_slot(
        render_view_id,
        source,
        columns,
        render_rows,
        consumes=binding,
        cursors=cursors,
        full_rows=effective_full_rows,
        # Width tiers are terminal widths as the user sees them; the chrome takes three.
        tier_columns=max(0, width),
        comparison=mounts[0].get("comparison") if len(mounts) == 1 else None,
        inspecting_comparison=state.inspecting is not None,
        **({"review_criterion": criterion} if criterion else {}),
        **({"review_checks": mounts[0]["review_checks"]} if len(mounts) == 1 and mounts[0].get("review_checks") else {}),
    )
    all_lines = tuple(rendered_slot.lines) if rendered_slot is not None else ()
    frame_ir = rendered_slot.frame_ir if rendered_slot is not None else None
    selectable_keys = tuple(line.key for line in all_lines if line.key is not None)
    if comparison:
        selectable_keys = tuple(dict.fromkeys(selectable_keys))
    if (comparison or criterion) and state.selected_key is None and state.inspecting is None and selectable_keys:
        state.selected_key = selectable_keys[0]
    citation = state.citation
    if citation is not None and citation.key is not None and citation.key not in selectable_keys:
        # The cited row is not in this view (another view, or gone after a refresh).
        citation = Citation(citation.ref, CitationState.NOT_SELECTABLE)
    if citation is not None and (row := citation.row(columns)) is not None:
        all_lines = (row, *all_lines)
    raw_scroll = state.inspect_scroll if state.inspecting is not None else state.scroll_offset
    max_scroll = max(0, len(all_lines) - body_rows)
    scroll = min(raw_scroll, max_scroll)
    if state.inspecting is not None:
        state.inspect_scroll = scroll
    else:
        state.scroll_offset = scroll
    visible = all_lines[scroll : scroll + body_rows] if body_rows else ()
    entry = host.sources.get(source) or host.declared.get(source)
    # Use the same snapshot as the evidence rows. A connected subscription
    # can still be showing a recorded, stale source.
    health = rendered_slot.health if rendered_slot is not None else Health.UNAVAILABLE
    selected = state.selected_key if comparison and state.selected_key in selectable_keys else None
    if comparison and len(visible) < body_rows:
        if state.inspecting is None and selected is not None:
            action = _first_fitting((
                f"Enter inspect {_short_inspect_id(selected)} · ↑↓ select",
                "Enter inspect · ↑↓ select", "Enter inspect", "Enter",
            ), columns)
        elif max_scroll == 0 and state.inspecting is not None:
            actions = []
            if state.inspecting in selectable_keys:
                index = selectable_keys.index(state.inspecting)
                if index:
                    actions.append("↑ " + _short_inspect_id(selectable_keys[index - 1]))
                if index + 1 < len(selectable_keys):
                    actions.append("↓ " + _short_inspect_id(selectable_keys[index + 1]))
            action = _first_fitting((" · ".join([*actions, "Esc Back"]), "↑↓ select · Esc Back", "Esc Back"), columns)
        else:
            action = ""
        if action:
            visible += (StyledLine(fit_cells(sanitize_text(action), columns), Style.MUTED),)
    progress_mismatch = bool(getattr(entry, "progress_mismatch", False))
    header_text, header_style = header_badge(
        view_id, state, columns, health, selected_episode=selected, inspect_hint=inspect_hint,
        settled_phase=_settled_eval_phase(entry),
        progress_mismatch=progress_mismatch,
        shown=None if entry is None else entry.shown,
    )
    return RenderedSourceFrame(
        header_text=header_text,
        header_style=header_style,
        visible_lines=visible,
        all_lines=all_lines,
        selectable_keys=selectable_keys,
        body_rows=body_rows,
        scroll_offset=scroll,
        comparison=comparison,
        marked_row=(
            None
            if state.inspecting is not None and not (len(mounts) == 1 and mounts[0].get("comparison"))
            else _selected_visible_row(all_lines, state, scroll, body_rows)
        ),
        frame_ir=frame_ir,
    )


_RESOURCE_VIEW = "glyph-resources"


def _with_resource_disputes(pack, client):
    from .resource_dispute_cli import attach_disputes

    render = pack.responsive
    if render is None:
        return pack

    def scoped(view, fact, live, context):
        if view == _RESOURCE_VIEW and "resource_view" in fact:
            fact = attach_disputes(client.state, client.run, fact)
        return render(view, fact, live, context)

    return replace(pack, responsive=scoped)


def open_source_view(
    client,
    source: str,
    view_id: str,
    *,
    revision: int | None = None,
    trial: str | None = None,
    panel: str | None = None,
    instance_id: str | None = None,
) -> None:
    if client.viewer is None and (revision is not None or trial is not None):
        raise ValueError("A scoped viewer key is required")
    if trial is not None and revision is None:
        raise ValueError("Trial evidence requires a pinned revision")
    if revision is not None:
        if panel is not None:
            raise ValueError("Panel selection requires a live view")
        from .rex_evidence import show_revision

        return show_revision(client, source, view_id, revision, trial)
    resolved_instance = resolve_view_instance_id(instance_id)
    state = client.send("source.snapshot", source=source, view_id=view_id)
    from .edition import BUILD_EDITION, Edition

    if client.viewer is None:
        from .downloaded_packs import owner_view

        pack = owner_view(state["registration"], source, view_id)
        if pack is None:
            raise ValueError("A scoped viewer key is required")
        if view_id == _RESOURCE_VIEW:
            pack = _with_resource_disputes(pack, client)
        host = SurfaceHost((pack,))
    elif BUILD_EDITION is Edition.PUBLIC:
        from synth_code_plugins._sdk.public_adapter import scoped_render_pack

        pack = scoped_render_pack(client, source, view_id, state)
        if pack is not None and view_id == _RESOURCE_VIEW:
            pack = _with_resource_disputes(pack, client)
        host = SurfaceHost((pack,)) if pack is not None else SurfaceHost()
    else:
        host = SurfaceHost()
    host.snapshot(state)
    run_curses(_viewer, client, host, source, view_id, state, panel, resolved_instance, state_dir=client.state)


def _viewer(screen, client, host, source, view_id, state, panel=None, instance_id: str | None = None):
    inp = TerminalInput(sys.stdin.fileno())
    try:
        with client.subscribe(
            after=state["cursor"],
            source=(source, view_id),
            wake=inp.wake,
        ) as subscription:
            _render(
                screen, inp, client, subscription, host, source, view_id, state["view"], panel,
                instance_id=instance_id,
            )
    finally:
        inp.close()


def _paused_frame(paused, height, width):
    columns, body_rows = max(0, width - 3), max(0, height - 2)
    rows = tuple(StyledLine(fit_cells(f"{label} {value}", columns)) for label, value in paused.rows())
    return RenderedSourceFrame(fit_cells("Paused", columns), "warning", rows[:body_rows],
                               rows, (), body_rows, 0)


def _measurement_clock(host, source, view_id, now_ms):
    """Return the visible validity state and time until the next local transition."""
    declared = host.declared.get(source)
    if source in host.sources or declared is None or view_id not in declared.views:
        return None, None
    state = declared.facts.get("state", {})
    if "measurement" not in state:
        return None, None
    try:
        measurement = SourceMeasurement.from_fact(state["measurement"])
    except ValueError:
        # The normal renderer displays invalid measurements as unavailable.
        return None, None
    if now_ms < measurement.source_time_ms:
        return False, measurement.source_time_ms - now_ms
    if now_ms < measurement.valid_until_ms:
        return True, measurement.valid_until_ms - now_ms
    return False, None


def _render(
    screen,
    inp,
    client,
    subscription,
    host,
    source,
    view_id,
    scoped,
    panel=None,
    *,
    instance_id: str | None = None,
):
    decoder = InputDecoder()
    styles = palette()
    pending = None
    retired = None
    pending_current = False
    hydrate = False
    error = ""
    last = None
    linked_rows = set()
    view_state = load_view_state(client.state, client.run, source, view_id, panel, instance_id=instance_id)
    last_frame = RenderedSourceFrame("", "brand", (), (), (), 0, 0)
    paused_measurements = None
    if view_id == _RESOURCE_VIEW:
        from .resource_dispute_cli import dispute_revision
    while True:
        for envelope in subscription.drain():
            kind = envelope["type"]
            if kind == "event":
                host.event(envelope["event"])
            elif kind == "live":
                scoped, refused = apply_live(host, envelope["frame"], scoped)
                if refused is not None:
                    error = refused.label
            elif kind == "caught_up":
                error = ""
                if "view" in envelope:
                    try:
                        scoped = _advance_scope(scoped, envelope, "view")
                    except wire.WireError as refused:
                        error = wire.WireRefusal(
                            wire.FrameType.CAUGHT_UP, refused.fault, refused.path, None, None
                        ).label
                hydrate = True
            elif kind in {"disconnected", "resyncing", "refused"}:
                host.disconnected()
                error = (
                    "Source access refused"
                    if kind == "refused"
                    else "Reconnecting source"
                )
                hydrate = False
                # A reply from the old subscription can complete after the live
                # projection has been cleared, even in the same drain batch.
                pending_current = False
        if retired is not None and retired.done():
            retired = None
        if pending is not None and pending.done():
            if pending_current:
                try:
                    host.snapshot(pending.result())
                except (OSError, ValueError, KeyError, TypeError):
                    error = "Source snapshot unavailable"
            pending = None
        if pending is not None and not pending_current and retired is None:
            # Allow fresh hydration alongside one abandoned request. A second
            # disconnect coalesces retries instead of accumulating workers.
            retired, pending = pending, None
        if hydrate and pending is None:
            pending = submit(
                client.send, "source.snapshot", source=source, view_id=view_id
            )
            pending_current = True
            pending.add_done_callback(lambda _: inp.wake())
            hydrate = False
        size = inp.window_size()
        if size is not None and size != screen.getmaxyx():
            curses.resize_term(*size)
        height, width = screen.getmaxyx()
        resource_revision = dispute_revision(client.state, client.run) if view_id == _RESOURCE_VIEW else None
        measurement_validity, _ = _measurement_clock(
            host, source, view_id, time_ns() // 1_000_000,
        )
        paused = None
        declared = host.declared.get(source)
        measurement_mounts = [
            mount["id"] for mount in scoped.get("mounts", ())
            if mount.get("source_id") == source and mount.get("view_id") == view_id
            and (panel is None or mount["id"] == panel)
        ]
        pause_eligible = (
            len(measurement_mounts) == 1 and declared is not None
            and declared.registration_sha256 is not None
            and "measurement" in declared.facts.get("state", {})
            and getattr(client, "viewer", None) is None
        )
        if pause_eligible:
            if paused_measurements is None:
                paused_measurements = PausedMeasurements(client, SnapshotReader(client), inline)
            paused = paused_measurements.get(measurement_mounts[0], source, view_id)
        signature = (
            height, width, host.generation, scoped, error, view_state.key_tuple(),
            resource_revision, measurement_validity if paused is None else None, paused,
        )
        if signature != last:
            if paused is None:
                last_frame = render_frame(host, source, view_id, scoped, height, width, view_state, panel)
            else:
                last_frame = _paused_frame(paused, height, width)
            linked_rows = _paint_frame(
                screen, styles, host, source, last_frame, height, width, error, linked_rows, client.run
            )
            last = signature
        input_timeout = decoder.timeout_ms(monotonic())
        current_validity, measurement_timeout = _measurement_clock(
            host, source, view_id, time_ns() // 1_000_000,
        )
        if current_validity != measurement_validity:
            # Expiry can fall during painting. Repaint before waiting indefinitely.
            continue
        if measurement_timeout is not None:
            input_timeout = (
                measurement_timeout if input_timeout is None else min(input_timeout, measurement_timeout)
            )
        if pause_eligible:
            input_timeout = PANEL_POLL_MS if input_timeout is None else min(input_timeout, PANEL_POLL_MS)
        inp.poll(input_timeout)
        events = (
            decode_batch(inp, decoder, monotonic)
            if inp.buf
            else [(decoder.on_timeout(monotonic()), 0)]
        )
        before = view_state.key_tuple()
        selected_before = view_state.selected_key, view_state.selected_occurrence
        quit_requested = apply_input(
            view_state,
            events,
            last_frame.selectable_keys,
            last_frame.body_rows,
            len(last_frame.all_lines),
            comparison=last_frame.comparison,
        )
        if (view_state.inspecting is None and view_state.selected_key is not None
                and selected_before != (view_state.selected_key, view_state.selected_occurrence)):
            index = _selected_index((line.key for line in last_frame.all_lines),
                                    view_state.selected_key, view_state.selected_occurrence)
            if index is not None:
                view_state.scroll_offset = min(index, max(view_state.scroll_offset, index - last_frame.body_rows + 1))
        if view_state.key_tuple() != before:
            save_view_state(client.state, client.run, source, view_id, view_state, panel, instance_id=instance_id)
        if quit_requested:
            return


def _paint_frame(screen, styles, host, source, frame, height, width, error, previous=None, run=""):
    from .rex_links import paint, trial_links

    if hasattr(screen, "getmaxyx"):
        max_height, max_width = screen.getmaxyx()
        height = min(height, max_height)
        width = min(width, max_width)
    columns = max(0, width - 3)
    screen.erase()
    if columns and height >= 2:
        header_limit = max(0, width - 2)
        header = in_screen_cells(fit_cells(frame.header_text, header_limit))
        if header:
            try:
                screen.addstr(0, 1, header, styles.get(frame.header_style, 0))
            except curses.error:
                pass
        has_footer = bool(error) or (len(frame.all_lines) > frame.body_rows and frame.body_rows > 0)
        max_body_row = height - 1 if has_footer else height
        for row, line in enumerate(frame.visible_lines, 1):
            if row >= max_body_row:
                break
            col = 1
            remaining = columns
            for span in scope_selection_spans(line):
                if remaining <= 0 or col >= width:
                    break
                fitted = in_screen_cells(fit_cells(span.text, remaining))
                if not fitted:
                    continue
                used = cell_width(fitted)
                if used <= 0 or col + used > width:
                    break
                try:
                    screen.addstr(row, col, fitted, _curses_span_attr(span, styles))
                except curses.error:
                    pass
                col += used
                remaining -= used
        if (
            frame.marked_row is not None
            and 0 <= frame.marked_row < len(frame.visible_lines)
            and frame.marked_row + 1 < max_body_row
        ):
            try:
                screen.addstr(frame.marked_row + 1, 0, SELECTION_MARKER, styles.get("selection", 0))
            except curses.error:
                pass
        if error:
            footer = in_screen_cells(fit_cells(error, columns))
            if footer:
                try:
                    screen.addstr(height - 1, 1, footer, styles.get("error", 0))
                except curses.error:
                    pass
        elif len(frame.all_lines) > frame.body_rows and frame.body_rows > 0:
            end_row = frame.scroll_offset + len(frame.visible_lines)
            indicator = f"Rows {frame.scroll_offset + 1}-{end_row}/{len(frame.all_lines)}"
            footer = in_screen_cells(fit_cells(indicator, columns))
            if footer:
                try:
                    screen.addstr(height - 1, 1, footer, styles.get("muted", 0))
                except curses.error:
                    pass
    screen.noutrefresh()
    _synchronized_update()
    if columns and source in host.sources and run:
        links = trial_links(run, host.sources[source], frame.visible_lines)
        paint(sys.stdout, frame.visible_lines, links, previous or set(), columns)
        return set(links)
    return set()


def _draw(
    screen,
    styles,
    host,
    source,
    view_id,
    scoped,
    height,
    width,
    error,
    previous=None,
    run="",
    view_state: SourceViewState | None = None,
    panel: str | None = None,
):
    frame = render_frame(host, source, view_id, scoped, height, width, view_state, panel)
    return _paint_frame(screen, styles, host, source, frame, height, width, error, previous, run)
