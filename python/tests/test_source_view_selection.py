"""Unit tests for selection-bleed scoping and synchronized ANSI rendering in source_view."""

from __future__ import annotations

import curses
import io

import pytest
from synth_code import source_view
from synth_code.plugin_host import SurfaceHost
from synth_code.source_view import (
    SELECTION_MARKER,
    RenderedSourceFrame,
    RenderMode,
    SourceViewState,
    render_ansi_frame,
    render_frame,
    resolve_render_mode,
    scope_selection_spans,
    write_ansi_frame,
)
from synth_code.views import CellLine, CellSpan, RenderedFrame, Style, StyledLine
from synth_code_plugins._sdk.contracts import (
    SYNTH_API,
    Activation,
    Density,
    EntrypointSpec,
    Manifest,
    PanelSpec,
    PrimitiveKind,
    SourceBounds,
    SourceSpec,
    Transport,
    ViewSpec,
)
from synth_code_plugins._sdk.pack import Pack
from synth_glyph.studio import (
    CellBuffer,
    CursorState,
    LinesNode,
    Scene,
    SectionNode,
    SemanticRole,
    SplitNode,
    TextSpan,
    apply_ansi,
    get_theme,
)


class _FakeScreen:
    """Minimal curses window recording every painted cell and attribute."""

    def __init__(self, height: int, width: int) -> None:
        self.height = height
        self.width = width
        self.calls: list[tuple[int, int, str, int]] = []
        self.cells: dict[tuple[int, int], tuple[str, int]] = {}
        self.refreshed = False

    def erase(self) -> None:
        self.calls.clear()
        self.cells.clear()

    def addstr(self, row: int, col: int, text: str, attr: int = 0) -> None:
        self.calls.append((row, col, text, attr))
        for offset, ch in enumerate(text):
            self.cells[(row, col + offset)] = (ch, attr)

    def noutrefresh(self) -> None:
        self.refreshed = True


def _sample_scene(*, badge: str = "LIVE", selected_label: str = "cand_01") -> Scene:
    left = SectionNode(
        title="Lineage",
        subtitle="active",
        accent=SemanticRole.ACCENT,
        child=LinesNode(
            rows=(
                (
                    TextSpan("› ", role=SemanticRole.ACCENT, bold=True),
                    TextSpan(selected_label, role=SemanticRole.INK, bold=True),
                ),
            )
        ),
    )
    right = SectionNode(
        title="Map",
        subtitle="9x9",
        child=LinesNode(
            rows=(
                (
                    TextSpan(" . ", role=SemanticRole.MUTED),
                    TextSpan(" T ", role=SemanticRole.GOOD, bold=True),
                    TextSpan(" P ", role=SemanticRole.ACCENT, bold=True),
                ),
            )
        ),
    )
    return Scene(
        title="Craftax Studio",
        tabs=(("overview", "Overview"),),
        active_tab="overview",
        badge=badge,
        root=SplitNode(direction="h", ratio=0.45, first=left, second=right, stack_below=40),
        footer_left="source:craftax",
        footer_right="step 12",
        cursor=CursorState(run="r1", trial=selected_label, theme="neutral-dark"),
    )


def _cell_styles(spans: tuple[StyledLine, ...]) -> list[tuple[str, Style]]:
    return [(ch, span.style) for span in spans for ch in span.text]


def test_selection_stays_bounded_inside_left_card_for_flattened_row() -> None:
    line = StyledLine("│ › cand_1  0.92 │  │  .  P  G  │", Style.SELECTED, key="cand_1")
    scoped = scope_selection_spans(line)
    assert "".join(span.text for span in scoped) == line.text

    per_cell = _cell_styles(scoped)
    first_close = line.text.index("│", 1)
    for idx, (ch, style) in enumerate(per_cell):
        if 1 <= idx < first_close:
            assert style is Style.SELECTED, f"expected SELECTED inside left card at col {idx} ({ch!r})"
        elif ch == "│":
            assert style is Style.MUTED, f"border glyph at col {idx} must never be SELECTED"
        else:
            assert style is Style.NORMAL, f"bleed past left card at col {idx} ({ch!r}): {style}"


def test_selection_bleed_stripped_from_full_row_cell_line_but_keeps_tile_colors() -> None:
    bleeding = CellLine.compose(
        CellSpan("│", Style.SELECTED, bg_rgb=(253, 102, 0)),
        CellSpan(" › cand_1 ", Style.SELECTED, fg_rgb=(255, 255, 255), bg_rgb=(253, 102, 0), bold=True),
        CellSpan("│", Style.SELECTED, bg_rgb=(253, 102, 0)),
        CellSpan("  ", Style.SELECTED, bg_rgb=(253, 102, 0)),
        CellSpan("│", Style.SELECTED, bg_rgb=(253, 102, 0)),
        CellSpan(" . ", Style.SELECTED, fg_rgb=(130, 130, 140), bg_rgb=(253, 102, 0)),
        CellSpan(" T ", Style.ADDED, fg_rgb=(74, 202, 128), bg_rgb=(20, 40, 28)),
        CellSpan("│", Style.SELECTED, bg_rgb=(253, 102, 0)),
        key="cand_1",
    )
    scoped = scope_selection_spans(bleeding)
    assert "".join(span.text for span in scoped) == bleeding.text

    # Left card content retains selection style and RGB background.
    assert isinstance(scoped[1], CellSpan)
    assert scoped[1].text == " › cand_1 "
    assert scoped[1].style is Style.SELECTED
    assert scoped[1].bg_rgb == (253, 102, 0)

    # Every span after the left card's closing │ has zero selection style.
    after_left = scoped[2:]
    assert all(span.style is not Style.SELECTED for span in after_left)
    # Downgraded tile drops selection bg_rgb while preserving its fg_rgb.
    dot_tile = next(span for span in after_left if span.text == " . ")
    assert isinstance(dot_tile, CellSpan)
    assert dot_tile.style is Style.NORMAL
    assert dot_tile.bg_rgb is None
    assert dot_tile.fg_rgb == (130, 130, 140)
    # Explicitly colored right-hand map tile is completely untouched.
    tree_tile = next(span for span in after_left if span.text == " T ")
    assert isinstance(tree_tile, CellSpan)
    assert tree_tile.style is Style.ADDED
    assert tree_tile.fg_rgb == (74, 202, 128)
    assert tree_tile.bg_rgb == (20, 40, 28)


def test_selection_scoping_covers_splits_indented_cards_and_rounded_corners() -> None:
    # Unboxed split row
    split_row = StyledLine("cand_1 · 0.92  │  .  P  G  │", Style.SELECTED, key="cand_1")
    split_cells = _cell_styles(scope_selection_spans(split_row))
    bar = split_row.text.index("│")
    assert all(style is Style.SELECTED for _, style in split_cells[:bar])
    assert all(style is not Style.SELECTED for _, style in split_cells[bar:])

    # Indented boxed card: outer leading whitespace must not be highlighted.
    indented = StyledLine("  │ cand_1 │  │ tile │", Style.SELECTED)
    indented_scoped = scope_selection_spans(indented)
    assert indented_scoped[0] == StyledLine("  ", Style.NORMAL)
    assert indented_scoped[1] == StyledLine("│", Style.MUTED)
    assert indented_scoped[2] == StyledLine(" cand_1 ", Style.SELECTED)
    assert all(span.style is not Style.SELECTED for span in indented_scoped[3:])

    # Blank selected row inside left card still highlights only its interior.
    blank_inside = StyledLine("│      │  │ tile │", Style.SELECTED)
    blank_scoped = scope_selection_spans(blank_inside)
    assert blank_scoped[0] == StyledLine("│", Style.MUTED)
    assert blank_scoped[1] == StyledLine("      ", Style.SELECTED)
    assert all(span.style is not Style.SELECTED for span in blank_scoped[2:])

    # Top and bottom rounded border rules get zero selection anywhere.
    for border_line in ("╭────────╮  ╭──────╮", "╰────────╯  ╰──────╯"):
        scoped = scope_selection_spans(StyledLine(border_line, Style.SELECTED))
        assert "".join(s.text for s in scoped) == border_line
        assert all(s.style is not Style.SELECTED for s in scoped)

    # Rounded border title row never highlights ╭/╮ or leaks into right card.
    title_row = StyledLine("╭─ cand_1 ─╮  ╭─ Map ─╮", Style.SELECTED)
    title_cells = _cell_styles(scope_selection_spans(title_row))
    close_corner = title_row.text.index("╮")
    assert title_cells[0] == ("╭", Style.MUTED)
    assert title_cells[close_corner] == ("╮", Style.MUTED)
    assert all(style is not Style.SELECTED for _, style in title_cells[close_corner:])

    # Right-pane-only selection when left card is unselected.
    right_only = CellLine.compose(
        StyledLine("│ cand_2 │  │", Style.MUTED),
        StyledLine(" P ", Style.SELECTED),
        StyledLine("│", Style.MUTED),
    )
    right_scoped = scope_selection_spans(right_only)
    selected_texts = [s.text for s in right_scoped if s.style is Style.SELECTED]
    assert selected_texts == [" P "]

    # Single-column line without borders is untouched.
    single = StyledLine("cand_1 · 0.92", Style.SELECTED, key="cand_1")
    assert scope_selection_spans(single) == (single,)


def test_curses_paint_frame_prevents_reverse_video_bleed_and_applies_span_attrs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(source_view, "_synchronized_update", lambda: None)
    row_text = "│ › cand_1  0.92 │  │  .  T  G  │"
    selected_row = StyledLine(row_text, Style.SELECTED, key="cand_1")
    attr_row = CellLine.compose(
        CellSpan("B", Style.NORMAL, bold=True),
        CellSpan("D", Style.NORMAL, dim=True),
        CellSpan("U", Style.NORMAL, underline=True),
        CellSpan("I", Style.NORMAL, italic=True),
    )
    frame = RenderedSourceFrame(
        header_text="glyph-job  ·  LIVE · following",
        header_style="brand",
        visible_lines=(selected_row, attr_row),
        all_lines=(selected_row, attr_row),
        selectable_keys=("cand_1",),
        body_rows=4,
        scroll_offset=0,
        marked_row=0,
    )
    styles = {
        "brand": curses.A_BOLD,
        "normal": curses.A_NORMAL,
        "muted": curses.A_DIM,
        "selection": curses.A_REVERSE | curses.A_BOLD,
        "error": curses.A_BOLD,
    }
    screen = _FakeScreen(height=6, width=40)
    host = SurfaceHost(())
    source_view._paint_frame(screen, styles, host, "src", frame, 6, 40, "")
    assert screen.refreshed

    # Left margin selection marker at col 0 stays highlighted.
    assert screen.cells[(1, 0)] == (SELECTION_MARKER, styles["selection"])

    # Inside row 1 (col offset +1), A_REVERSE appears strictly inside the left card.
    first_close = row_text.index("│", 1)
    for idx, expected_ch in enumerate(row_text):
        ch, attr = screen.cells[(1, 1 + idx)]
        assert ch == expected_ch
        has_reverse = bool(attr & curses.A_REVERSE)
        if 1 <= idx < first_close:
            assert has_reverse, f"missing reverse highlight at left-card col {idx}"
        else:
            assert not has_reverse, f"reverse-video bled onto col {idx} ({ch!r})"

    # CellSpan text attributes map onto curses flags on row 2.
    assert screen.cells[(2, 1)][1] & curses.A_BOLD
    assert screen.cells[(2, 2)][1] & curses.A_DIM
    assert screen.cells[(2, 3)][1] & curses.A_UNDERLINE
    expected_italic = getattr(curses, "A_ITALIC", 0)
    if expected_italic:
        assert screen.cells[(2, 4)][1] & expected_italic


def test_render_frame_propagates_frame_ir_and_cell_line_selection_keys() -> None:
    scene = _sample_scene()
    manifest = Manifest(
        id="glyph",
        version="0.0.4",
        synth_api=SYNTH_API,
        activation=Activation.EXPLICIT,
        permissions=frozenset(),
        entrypoints=EntrypointSpec(None, None, None, None),
        sources=(
            SourceSpec(
                id="craftax",
                dialect="glyph.event",
                dialect_version=1,
                schema_ref="state.v1",
                transport=Transport.LATEST_VALUE,
                bounds=SourceBounds(max_payload_bytes=4096, max_tail_bytes=None),
            ),
        ),
        panels=(PanelSpec(id="main", sources=("craftax",)),),
        cursors=(),
        views=(
            ViewSpec(
                id="glyph-job",
                panel="main",
                density=Density.FULL,
                primitive=PrimitiveKind.CARD,
                emits=(),
                consumes=(),
            ),
        ),
        tool=None,
    )
    row = CellLine.compose(
        StyledLine("│", Style.MUTED),
        CellSpan(" cand_01 ", Style.SELECTED, fg_rgb=(255, 255, 255), bg_rgb=(253, 102, 0)),
        StyledLine("│  │ . │", Style.MUTED),
        key="cand_01",
    )
    pack = Pack(
        manifest=manifest,
        schemas={"state.v1": {"type": "object"}},
        present=lambda *_args: None,
        skill="",
        default_tiling="balanced",
        follow=lambda *_args: None,
        launch_receipts=False,
        responsive=lambda *_args: RenderedFrame((row,), scene),
    )
    host = SurfaceHost((pack,))
    host.snapshot(
        {
            "registration": {
                "source": "craftax",
                "plugin": "glyph",
                "dialect": "glyph.event",
                "dialect_version": 1,
                "schema_ref": "state.v1",
                "views": ["glyph-job"],
            },
            "facts": {"state": {"seq": 1, "fact": {"payload": {}}}},
            "live": {"health": "connected", "streams": {}},
        }
    )
    state = SourceViewState(selected_key="cand_01")
    frame = render_frame(host, "craftax", "glyph-job", {}, height=12, width=60, view_state=state)
    assert frame.selectable_keys == ("cand_01",)
    assert frame.marked_row == 0
    assert frame.frame_ir is not None
    assert frame.frame_ir["schema"] == "synth.glyph-frame-ir.v1"
    assert frame.frame_ir["title"] == "Craftax Studio"


def test_synchronized_ansi_rendering_for_frame_ir_and_diff_equivalence() -> None:
    scene1 = _sample_scene(badge="LIVE", selected_label="cand_01")
    frame1 = RenderedSourceFrame(
        header_text="glyph-job",
        header_style="brand",
        visible_lines=(),
        all_lines=(),
        selectable_keys=(),
        body_rows=14,
        scroll_offset=0,
        frame_ir=RenderedFrame((), scene1).frame_ir,
    )
    res1 = render_ansi_frame(
        frame1, 80, 18, mode=RenderMode.ANSI_TRUECOLOR, environ={}
    )
    assert res1.mode is RenderMode.ANSI_TRUECOLOR
    assert res1.payload.startswith("\x1b[?2026h")
    assert res1.payload.endswith("\x1b[?2026l")
    assert "\x1b[38;2;" in res1.payload
    assert "\x1b[48;2;" in res1.payload
    assert res1.changed_cells == res1.buffer.w * res1.buffer.h

    out = io.StringIO()
    assert write_ansi_frame(out, res1) == len(res1.payload)
    assert out.getvalue() == res1.payload

    # Identical idle frame produces zero bytes.
    idle = render_ansi_frame(
        frame1, 80, 18, mode=RenderMode.ANSI_TRUECOLOR, prev_buf=res1.buffer, environ={}
    )
    assert idle.payload == ""
    assert idle.changed_cells == 0
    assert write_ansi_frame(io.StringIO(), idle) == 0

    # Incremental update emits minimal synchronized diff matching cell-for-cell.
    scene2 = _sample_scene(badge="DONE", selected_label="cand_02")
    frame2 = RenderedSourceFrame(
        header_text="glyph-job",
        header_style="brand",
        visible_lines=(),
        all_lines=(),
        selectable_keys=(),
        body_rows=14,
        scroll_offset=0,
        frame_ir=RenderedFrame((), scene2).frame_ir,
    )
    res2 = render_ansi_frame(
        frame2, 80, 18, mode=RenderMode.ANSI_TRUECOLOR, prev_buf=res1.buffer, environ={}
    )
    assert res2.payload.startswith("\x1b[?2026h")
    assert res2.payload.endswith("\x1b[?2026l")
    assert 0 < res2.changed_cells < res2.buffer.w * res2.buffer.h

    virtual = CellBuffer(
        res1.buffer.w, res1.buffer.h, res1.buffer.default_fg, res1.buffer.default_bg
    )
    apply_ansi(virtual, res1.payload)
    apply_ansi(virtual, res2.payload)
    assert virtual.cells == res2.buffer.cells

    # 256-color and plain-text modes.
    res_256 = render_ansi_frame(frame1, 80, 18, mode=RenderMode.ANSI_256, environ={})
    assert res_256.payload.startswith("\x1b[?2026h")
    assert res_256.payload.endswith("\x1b[?2026l")
    assert "\x1b[38;5;" in res_256.payload
    assert "\x1b[38;2;" not in res_256.payload

    res_plain = render_ansi_frame(frame1, 80, 18, mode=RenderMode.PLAIN_TEXT, environ={})
    assert "\x1b" not in res_plain.payload
    assert "Craftax Studio" in res_plain.payload

    with pytest.raises(ValueError, match="ANSI or plain_text"):
        render_ansi_frame(frame1, 80, 18, mode=RenderMode.CURSES, environ={})


def test_synchronized_ansi_lines_mode_scopes_selection_and_preserves_tile_rgb() -> None:
    row = CellLine.compose(
        StyledLine("│ › cand_1 │  │", Style.SELECTED),
        CellSpan(" T ", Style.ADDED, fg_rgb=(74, 202, 128), bg_rgb=(20, 40, 28), bold=True),
        StyledLine("│", Style.SELECTED),
        key="cand_1",
    )
    frame = RenderedSourceFrame(
        header_text="glyph-job · LIVE",
        header_style="brand",
        visible_lines=(row,),
        all_lines=(row,),
        selectable_keys=("cand_1",),
        body_rows=4,
        scroll_offset=0,
        marked_row=0,
    )
    res = render_ansi_frame(
        frame, 40, 6, mode=RenderMode.ANSI_TRUECOLOR, theme_name="neutral-dark", environ={}
    )
    assert res.payload.startswith("\x1b[?2026h")
    assert res.payload.endswith("\x1b[?2026l")

    theme = get_theme("neutral-dark")
    default_bg = theme.color(SemanticRole.BG)
    accent_bg = theme.color(SemanticRole.ACCENT)
    buf = res.buffer
    # Left border │ at col 1 is NOT selection-highlighted.
    assert buf.get(1, 1)[0] == "│"
    assert buf.get(1, 1)[2] == default_bg
    # Interior " › cand_1 " at cols 2..11 has accent selection background.
    for col in range(2, 12):
        assert buf.get(col, 1)[2] == accent_bg
    # Closing │ (col 12), gutter (cols 13..14), right opening │ (col 15) have default bg.
    for col in (12, 13, 14, 15):
        assert buf.get(col, 1)[2] == default_bg
    # Right-hand tree tile keeps exact explicit truecolor fg/bg.
    ch, fg, bg, bold = buf.get(17, 1)
    assert (ch, fg, bg, bold) == ("T", (74, 202, 128), (20, 40, 28), True)
    # Right closing │ has default bg.
    assert buf.get(19, 1)[0] == "│"
    assert buf.get(19, 1)[2] == default_bg


def test_resolve_render_mode_contract() -> None:
    assert resolve_render_mode(has_frame_ir=False, is_tty=True, environ={}) is RenderMode.CURSES
    assert (
        resolve_render_mode(
            has_frame_ir=True,
            is_tty=True,
            environ={"COLORTERM": "truecolor"},
        )
        is RenderMode.ANSI_TRUECOLOR
    )
    assert (
        resolve_render_mode(
            has_frame_ir=True,
            is_tty=True,
            environ={"TERM": "xterm-256color"},
        )
        is RenderMode.ANSI_256
    )
    assert (
        resolve_render_mode(
            has_frame_ir=True,
            is_tty=True,
            environ={"COLORTERM": "truecolor", "NO_COLOR": "1"},
        )
        is RenderMode.PLAIN_TEXT
    )
    assert (
        resolve_render_mode(
            has_frame_ir=True,
            is_tty=False,
            environ={"COLORTERM": "truecolor"},
        )
        is RenderMode.PLAIN_TEXT
    )
    assert (
        resolve_render_mode(
            has_frame_ir=False,
            is_tty=False,
            environ={"SYNTH_CODE_RENDER_MODE": "ansi_truecolor"},
        )
        is RenderMode.ANSI_TRUECOLOR
    )
    assert resolve_render_mode(explicit="ansi_256", environ={}) is RenderMode.ANSI_256
    with pytest.raises(ValueError):
        resolve_render_mode(explicit="invalid_mode", environ={})


def test_render_ansi_frame_fails_explicitly_without_studio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.util

    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: None)
    frame = RenderedSourceFrame("h", "brand", (), (), (), 4, 0)
    with pytest.raises(RuntimeError, match="synth_glyph\\.studio"):
        render_ansi_frame(frame, 40, 8, mode=RenderMode.ANSI_TRUECOLOR, environ={})
