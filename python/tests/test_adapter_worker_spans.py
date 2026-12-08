"""Unit tests for lossless CellLine.spans and optional FrameIR JSON transport."""

from __future__ import annotations

import copy
import io
import json
from concurrent.futures import Future
from types import SimpleNamespace

import pytest
from synth_code.views import (
    FRAME_IR_SCHEMA,
    MAX_LINE_SPANS,
    CellLine,
    CellSpan,
    Density,
    Extent,
    FrameIRValidationError,
    Health,
    Layout,
    RenderContext,
    RenderedFrame,
    Slot,
    SourceSnapshot,
    Style,
    StyledLine,
    Tiling,
    ViewEngine,
    ViewMount,
)
from synth_code.views.primitives import Payload
from synth_code_plugins._sdk import adapter_worker, public_adapter
from synth_code_plugins._sdk.backend_process import BackendRefused
from synth_code_plugins._sdk.render_wire import (
    decode_render_reply,
    encode_line,
    encode_render_result,
)
from synth_glyph.studio import (
    CursorState,
    KPIItem,
    KPIStripNode,
    LinesNode,
    Measured,
    Scene,
    SectionNode,
    SemanticRole,
    Size,
    SplitNode,
    TextSpan,
    Unavailable,
    VectorNode,
    VPin,
    VPolyline,
    scene_from_json,
)


def _sample_scene(*, title: str = "Craftax Beam", step: int = 4) -> Scene:
    left = SectionNode(
        title="Frontier",
        subtitle="top candidates",
        accent=SemanticRole.ACCENT,
        child=LinesNode(
            rows=(
                (
                    TextSpan("› ", role=SemanticRole.ACCENT, bold=True),
                    TextSpan("cand_01", role=SemanticRole.INK, bg_role=SemanticRole.SURFACE),
                    TextSpan("  0.94", role=SemanticRole.GOOD, bold=True),
                ),
            )
        ),
    )
    right = SectionNode(
        title="Rollout",
        subtitle="step curve",
        child=VectorNode(
            ops=(
                VPolyline(
                    pts=((0.0, 0.9), (0.5, 0.5), (1.0, 0.1)),
                    role=SemanticRole.GOOD,
                ),
                VPin(x=1.0, y=0.1, text="0.94", role=SemanticRole.INK, bold=True),
            ),
            bottom_axis="steps",
        ),
    )
    kpi = KPIStripNode(
        items=(
            KPIItem("Best", Measured(0.94, unit="pts"), delta="+0.12"),
            KPIItem("Held-out", Unavailable("pending_eval", "missing")),
        )
    )
    root = SplitNode(
        direction="v",
        ratio=0.3,
        first=kpi,
        second=SplitNode(direction="h", ratio=0.45, first=left, second=right),
        size=Size.fill(),
    )
    return Scene(
        title=title,
        tabs=(("live", "Live"), ("eval", "Eval")),
        active_tab="live",
        badge="LIVE",
        root=root,
        footer_left="run-42",
        footer_right=f"step {step}",
        cursor=CursorState(run="run-42", trial="cand_01", step=step, theme="neutral-dark"),
    )


def _wire_round_trip(output: object, limit: int = 40) -> tuple[dict, RenderedFrame]:
    encoded = encode_render_result(output, limit)
    raw_json = json.dumps({"version": 1, "result": encoded}, allow_nan=False, separators=(",", ":"))
    envelope = json.loads(raw_json)
    decoded = decode_render_reply(envelope["result"], limit)
    return envelope["result"], decoded


def test_legacy_plain_styled_lines_round_trip_and_compat() -> None:
    lines = (
        StyledLine("Header", Style.HEADING),
        StyledLine("cand_01 · 0.94", Style.SELECTED, "cand_01"),
        StyledLine("plain muted", Style.MUTED, None),
    )
    wire_result, decoded = _wire_round_trip(lines, limit=10)
    assert set(wire_result) == {"lines"}
    assert wire_result["lines"] == [
        ["Header", "brand", None],
        ["cand_01 · 0.94", "selection", "cand_01"],
        ["plain muted", "muted", None],
    ]
    assert decoded.frame_ir is None
    assert decoded.lines == lines
    assert public_adapter._render_lines(wire_result, 10) == lines

    # Row truncation on encode and refusal on decode.
    truncated = encode_render_result(lines, 2)
    assert len(truncated["lines"]) == 2
    with pytest.raises(BackendRefused) as exc_info:
        decode_render_reply(wire_result, 2)
    assert (exc_info.value.code, exc_info.value.cause) == ("plugin_output_invalid", "row_limit")

    # Legacy ANSI stripping in plain StyledLine text & key.
    dirty = {"lines": [["hi\x1b[31m!", "normal", "\x1b[31m"]]}
    cleaned = public_adapter._render_lines(dirty, 5)
    assert cleaned == (StyledLine("hi!", Style.NORMAL, None),)


def test_cell_line_spans_lossless_json_round_trip() -> None:
    rich_row = CellLine.compose(
        StyledLine("│", Style.MUTED),
        CellSpan(
            " › cand_01 ",
            Style.SELECTED,
            fg_rgb=(255, 252, 246),
            bg_rgb=(253, 102, 0),
            bold=True,
            italic=True,
            role=SemanticRole.ACCENT,
        ),
        StyledLine("│  │", Style.MUTED),
        CellSpan(" T ", Style.ADDED, fg_rgb=(74, 202, 128), bg_rgb=(20, 40, 28), dim=True),
        CellSpan("⣿🬀", Style.HEADING, fg_rgb=(96, 165, 250), underline=True),
        StyledLine("│", Style.MUTED),
        style=Style.NORMAL,
        key="cand_01",
    )
    plain_segmented = CellLine.compose(
        StyledLine("╭──╮", Style.MUTED),
        StyledLine(" ok", Style.ADDED),
    )
    empty_segmented = CellLine.compose()
    legacy_row = StyledLine("summary · 3 rows", Style.MUTED)

    wire_result, decoded = _wire_round_trip(
        (rich_row, plain_segmented, empty_segmented, legacy_row),
        limit=10,
    )
    assert decoded.frame_ir is None
    assert decoded.lines == (rich_row, plain_segmented, empty_segmented, legacy_row)

    # Compact emission omits default False / None attributes.
    border_wire = wire_result["lines"][0][3][0]
    assert border_wire == {"text": "│", "style": "muted"}
    selected_wire = wire_result["lines"][0][3][1]
    assert selected_wire == {
        "text": " › cand_01 ",
        "style": "selection",
        "role": "accent",
        "fg_rgb": [255, 252, 246],
        "bg_rgb": [253, 102, 0],
        "bold": True,
        "italic": True,
    }
    # Verify decoded span types and RGB tuples.
    decoded_rich = decoded.lines[0]
    assert isinstance(decoded_rich, CellLine)
    assert decoded_rich.key == "cand_01"
    span_sel = decoded_rich.spans[1]
    assert isinstance(span_sel, CellSpan)
    assert span_sel.fg_rgb == (255, 252, 246)
    assert span_sel.bg_rgb == (253, 102, 0)
    assert (span_sel.bold, span_sel.dim, span_sel.italic, span_sel.underline) == (
        True,
        False,
        True,
        False,
    )
    assert span_sel.role == "accent"

    # Explicit null / false optional fields are also accepted strictly.
    explicit_reply = {
        "lines": [
            [
                "ab",
                "normal",
                None,
                [
                    {
                        "text": "a",
                        "style": "normal",
                        "role": None,
                        "fg_rgb": None,
                        "bg_rgb": None,
                        "bold": False,
                        "dim": False,
                        "italic": False,
                        "underline": False,
                    },
                    {"text": "b", "style": "side", "fg_rgb": [10, 20, 30], "underline": True},
                ],
            ]
        ]
    }
    explicit_decoded = decode_render_reply(explicit_reply, 5)
    assert explicit_decoded.lines == (
        CellLine.compose(
            StyledLine("a", Style.NORMAL),
            CellSpan("b", Style.ADDED, fg_rgb=(10, 20, 30), underline=True),
        ),
    )


@pytest.mark.parametrize(
    ("reply", "expected_code", "expected_cause"),
    [
        ({"lines": [], "extra": 1}, "plugin_ui_refused", "protected_surface"),
        ({"lines": [["a", "normal"]]}, "plugin_output_invalid", "row_shape"),
        ({"lines": [["a", "bogus", None]]}, "plugin_ui_refused", "unknown_style"),
        (
            {"lines": [["a", "normal", None, [{"text": "a", "style": "normal", "extra": 1}]]]},
            "plugin_output_invalid",
            "span_unknown_field",
        ),
        (
            {"lines": [["a", "normal", None, [{"text": "a"}]]]},
            "plugin_output_invalid",
            "span_shape",
        ),
        (
            {"lines": [["innocent", "normal", None, [{"text": "spoofed", "style": "normal"}]]]},
            "plugin_output_invalid",
            "span_text_mismatch",
        ),
        (
            {"lines": [["a", "normal", None, [{"text": "a", "style": "normal", "fg_rgb": [256, 0, 0]}]]]},
            "plugin_output_invalid",
            "span_rgb",
        ),
        (
            {"lines": [["a", "normal", None, [{"text": "a", "style": "normal", "bg_rgb": [True, 0, 0]}]]]},
            "plugin_output_invalid",
            "span_rgb",
        ),
        (
            {"lines": [["a", "normal", None, [{"text": "a", "style": "normal", "fg_rgb": [1, 2]}]]]},
            "plugin_output_invalid",
            "span_rgb",
        ),
        (
            {"lines": [["a", "normal", None, [{"text": "a", "style": "normal", "bold": 1}]]]},
            "plugin_output_invalid",
            "span_attr",
        ),
        (
            {"lines": [["a", "normal", None, [{"text": "a", "style": "normal", "italic": "true"}]]]},
            "plugin_output_invalid",
            "span_attr",
        ),
        (
            {"lines": [["a", "normal", None, [{"text": "a", "style": "nope"}]]]},
            "plugin_ui_refused",
            "unknown_style",
        ),
        (
            {"lines": [["a", "normal", None, [{"text": "a", "style": "normal", "role": "neon"}]]]},
            "plugin_ui_refused",
            "unknown_role",
        ),
        (
            {
                "lines": [
                    [
                        "x" * (MAX_LINE_SPANS + 1),
                        "normal",
                        None,
                        [{"text": "x", "style": "normal"}] * (MAX_LINE_SPANS + 1),
                    ]
                ]
            },
            "plugin_output_invalid",
            "span_limit",
        ),
    ],
)
def test_decode_rejects_malformed_span_payloads(
    reply: dict, expected_code: str, expected_cause: str
) -> None:
    with pytest.raises(BackendRefused) as exc_info:
        decode_render_reply(reply, 10)
    assert exc_info.value.code == expected_code
    assert exc_info.value.cause == expected_cause


def test_encode_rejects_inconsistent_cell_line_and_keyed_span() -> None:
    with pytest.raises(ValueError, match="disagrees"):
        encode_line(CellLine("abc", Style.NORMAL, None, spans=(StyledLine("xyz"),)))
    with pytest.raises(ValueError, match="row key"):
        encode_line(CellLine.compose(StyledLine("x", Style.NORMAL, key="nested")))


def test_frame_ir_lossless_json_round_trip_and_isolation() -> None:
    scene = _sample_scene()
    fallback_lines = (
        CellLine.compose(
            CellSpan("Craftax", Style.HEADING, fg_rgb=(253, 102, 0), bold=True),
            StyledLine(" · live", Style.MUTED),
            key="cand_01",
        ),
    )
    frame = RenderedFrame(lines=fallback_lines, frame_ir=scene)
    wire_result, decoded = _wire_round_trip(frame, limit=20)
    assert set(wire_result) == {"lines", "frame_ir"}
    assert decoded.lines == fallback_lines
    assert decoded.frame_ir is not None
    assert decoded.frame_ir["schema"] == FRAME_IR_SCHEMA
    reconstructed = scene_from_json(json.dumps(decoded.frame_ir, allow_nan=False))
    assert reconstructed == scene

    # Legacy _render_lines remains compatible when valid frame_ir is attached.
    assert public_adapter._render_lines(wire_result, 20) == fallback_lines

    # Mutating the input mapping does not mutate RenderedFrame.frame_ir.
    mutated = copy.deepcopy(wire_result["frame_ir"])
    owned = RenderedFrame(lines=(), frame_ir=mutated)
    mutated["title"] = "MUTATED"
    assert owned.frame_ir is not None
    assert owned.frame_ir["title"] == "Craftax Beam"


@pytest.mark.parametrize(
    "escape_seq",
    ["\x1b[31mred\x1b[0m", "lone\x1besc", "\x1b]8;;https://evil\x07link", "\x9b31m", "\x9d0;x"],
)
def test_frame_ir_rejects_raw_ansi_in_all_text_positions(escape_seq: str) -> None:
    base = encode_render_result(RenderedFrame(lines=(), frame_ir=_sample_scene()), 5)["frame_ir"]

    # 1. Top-level scene title
    bad_title = copy.deepcopy(base)
    bad_title["title"] = f"ok {escape_seq}"

    # 2. Nested LinesNode TextSpan.text
    bad_span = copy.deepcopy(base)
    bad_span["root"]["second"]["first"]["child"]["rows"][0][1]["text"] = escape_seq

    # 3. Nested VectorNode VPin.text
    bad_pin = copy.deepcopy(base)
    bad_pin["root"]["second"]["second"]["child"]["ops"][1]["text"] = escape_seq

    # 4. CursorState field
    bad_cursor = copy.deepcopy(base)
    bad_cursor["cursor"]["run"] = escape_seq

    # 5. Dict key
    bad_key = copy.deepcopy(base)
    bad_key[f"k{escape_seq}"] = "x"

    for payload in (bad_title, bad_span, bad_pin, bad_cursor, bad_key):
        with pytest.raises(BackendRefused) as exc_info:
            decode_render_reply({"lines": [], "frame_ir": payload}, 5)
        assert (exc_info.value.code, exc_info.value.cause) == (
            "plugin_output_invalid",
            "frame_ir_raw_ansi",
        )
        # _render_lines must also fail closed on injected frame_ir.
        with pytest.raises(BackendRefused) as legacy_exc:
            public_adapter._render_lines({"lines": [], "frame_ir": payload}, 5)
        assert legacy_exc.value.cause == "frame_ir_raw_ansi"
        # Producer boundary fails closed too.
        with pytest.raises(FrameIRValidationError) as prod_exc:
            RenderedFrame(lines=(), frame_ir=payload)
        assert prod_exc.value.cause == "frame_ir_raw_ansi"


def test_frame_ir_rejects_schema_shape_type_and_non_finite_errors() -> None:
    base = encode_render_result(RenderedFrame(lines=(), frame_ir=_sample_scene()), 5)["frame_ir"]

    wrong_schema = copy.deepcopy(base)
    wrong_schema["schema"] = "synth.glyph-frame-ir.v99"
    with pytest.raises(BackendRefused) as exc_info:
        decode_render_reply({"lines": [], "frame_ir": wrong_schema}, 5)
    assert exc_info.value.cause == "frame_ir_schema"

    extra_field = copy.deepcopy(base)
    extra_field["unexpected"] = True
    with pytest.raises(BackendRefused) as exc_info:
        decode_render_reply({"lines": [], "frame_ir": extra_field}, 5)
    assert exc_info.value.cause == "frame_ir_shape"

    bad_float = copy.deepcopy(base)
    bad_float["root"]["ratio"] = float("nan")
    with pytest.raises(BackendRefused) as exc_info:
        decode_render_reply({"lines": [], "frame_ir": bad_float}, 5)
    assert exc_info.value.cause == "frame_ir_non_finite"

    with pytest.raises(BackendRefused) as exc_info:
        decode_render_reply({"lines": [], "frame_ir": "not-an-object"}, 5)
    assert exc_info.value.cause == "frame_ir_type"

    bad_node = copy.deepcopy(base)
    bad_node["root"]["second"]["first"]["child"]["extra_nested"] = 123
    with pytest.raises(BackendRefused) as exc_info:
        decode_render_reply({"lines": [], "frame_ir": bad_node}, 5)
    assert exc_info.value.cause == "frame_ir_invalid"


def test_adapter_worker_main_and_view_renderer_round_trip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scene = _sample_scene()
    row = CellLine.compose(
        CellSpan("P", Style.SELECTED, fg_rgb=(253, 102, 0), bold=True),
        StyledLine(" goal", Style.ADDED),
        key="cand_01",
    )
    fake_pack = SimpleNamespace(
        manifest=SimpleNamespace(id="glyph"),
        responsive=lambda view, fact, live, ctx: RenderedFrame((row,), scene),
        present=None,
    )
    monkeypatch.setattr(
        adapter_worker.importlib,
        "import_module",
        lambda name: SimpleNamespace(PACK=fake_pack),
    )
    request = {
        "version": 1,
        "pack": "glyph",
        "verb": "render",
        "arguments": {
            "view": "glyph-job",
            "fact": {},
            "live": {},
            "density": "full",
            "columns": 80,
            "rows": 20,
            "selected": "cand_01",
            "tier_columns": 83,
        },
    }
    stdout = io.StringIO()
    monkeypatch.setattr(adapter_worker.sys, "stdin", io.StringIO(json.dumps(request)))
    monkeypatch.setattr(adapter_worker.sys, "stdout", stdout)
    adapter_worker.main()

    envelope = json.loads(stdout.getvalue())
    assert envelope["version"] == 1
    decoded = decode_render_reply(envelope["result"], 20)
    assert decoded.lines == (row,)
    assert scene_from_json(json.dumps(decoded.frame_ir, allow_nan=False)) == scene

    # Verify _ViewRenderer caches and returns RenderedFrame when frame_ir is present.
    ctx = RenderContext(Density.FULL, 80, 20, "cand_01")
    renderer = public_adapter._ViewRenderer("glyph", lambda: None)
    args = public_adapter._render_arguments("glyph-job", {}, {}, ctx)
    done: Future = Future()
    done.set_result(envelope["result"])
    renderer.key = args
    renderer.future = done
    result = renderer("glyph-job", {}, {}, ctx)
    assert isinstance(result, RenderedFrame)
    assert result.lines == (row,)
    assert result.frame_ir == decoded.frame_ir

    # And returns plain tuple[StyledLine, ...] when frame_ir is absent.
    plain_done: Future = Future()
    plain_done.set_result({"lines": [["plain", "normal", None]]})
    renderer.key = args
    renderer.future = plain_done
    plain_result = renderer("glyph-job", {}, {}, ctx)
    assert type(plain_result) is tuple
    assert plain_result == (StyledLine("plain", Style.NORMAL),)

    # And refuses injected ANSI in frame_ir with an explicit error row.
    bad_ir = copy.deepcopy(envelope["result"]["frame_ir"])
    bad_ir["badge"] = "LIVE\x1b[31m"
    bad_done: Future = Future()
    bad_done.set_result({"lines": [["ok", "normal", None]], "frame_ir": bad_ir})
    renderer.key = args
    renderer.future = bad_done
    err_result = renderer("glyph-job", {}, {}, ctx)
    assert type(err_result) is tuple
    assert err_result == (StyledLine("plugin_output_invalid", Style.ERROR),)


def test_view_engine_fit_preserves_cell_span_key_and_frame_ir() -> None:
    scene = _sample_scene()
    row = CellLine.compose(
        StyledLine("│", Style.MUTED),
        CellSpan(
            "cand_01",
            Style.SELECTED,
            fg_rgb=(255, 255, 255),
            bg_rgb=(253, 102, 0),
            bold=True,
            italic=True,
            underline=True,
            role="accent",
        ),
        StyledLine("│ tail-clipped-here", Style.MUTED),
        style=Style.NORMAL,
        key="cand_01",
    )
    engine = ViewEngine({"v": lambda _content, _ctx: RenderedFrame((row,), scene)})
    mount = ViewMount("v", "s", Slot.REX_RIGHT, Density.FULL)
    layout = Layout(1, Tiling.BALANCED, (mount,))
    frame = engine.render_regions(
        layout,
        {"s": SourceSnapshot(1, Payload("glyph", {}, {}), Health.CONNECTED)},
        columns=12,
        regions={Slot.REX_RIGHT: Extent(12, 4)},
    )
    assert len(frame.slots) == 1
    slot = frame.slots[0]
    assert slot.frame_ir is not None
    assert slot.frame_ir["schema"] == FRAME_IR_SCHEMA
    assert slot.selectable_keys == ("cand_01",)
    fitted = slot.lines[0]
    assert isinstance(fitted, CellLine)
    assert fitted.key == "cand_01"
    assert fitted.text == "│cand_01│ ta"
    span = fitted.spans[1]
    assert isinstance(span, CellSpan)
    assert span.fg_rgb == (255, 255, 255)
    assert span.bg_rgb == (253, 102, 0)
    assert (span.bold, span.italic, span.underline, span.role) == (True, True, True, "accent")


def test_scoped_render_pack_preserves_spans_and_frame_ir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from synth_code_plugins._sdk import backend_environment
    from synth_code_plugins._sdk.contracts import (
        SYNTH_API,
        Activation,
        EntrypointSpec,
        Manifest,
        PanelSpec,
        PrimitiveKind,
        SourceBounds,
        SourceSpec,
        Transport,
        ViewSpec,
    )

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
    snapshot = {
        "render_digest": "abc123",
        "registration": {
            "plugin": "glyph",
            "source": "craftax",
            "views": ["glyph-job"],
        },
    }
    scene = _sample_scene()
    row = CellLine.compose(
        StyledLine("│", Style.MUTED),
        CellSpan(" P ", Style.SELECTED, fg_rgb=(253, 102, 0), bold=True),
        StyledLine("│", Style.MUTED),
        key="cand_01",
    )
    replies = [
        {"schemas": {}, "tiling": "balanced", "wire": {}},
        encode_render_result(RenderedFrame((row,), scene), 10),
        encode_render_result((row,), 10),
    ]
    monkeypatch.setattr(
        backend_environment,
        "bundled_backend",
        lambda _name: SimpleNamespace(digest="abc123", manifest=manifest),
    )
    monkeypatch.setattr(backend_environment, "verified_environment", lambda *_a: True)
    monkeypatch.setattr(public_adapter, "_invoke", lambda *_a, **_kw: replies.pop(0))

    client = SimpleNamespace(viewer="scoped-token", send=lambda *_a, **_kw: snapshot)
    pack = public_adapter.scoped_render_pack(client, "craftax", "glyph-job", snapshot)
    assert pack is not None and pack.responsive is not None

    ctx = RenderContext(Density.FULL, 80, 10, "cand_01")
    with_ir = pack.responsive("glyph-job", {}, {}, ctx)
    assert isinstance(with_ir, RenderedFrame)
    assert with_ir.lines == (row,)
    assert scene_from_json(json.dumps(with_ir.frame_ir, allow_nan=False)) == scene

    without_ir = pack.responsive("glyph-job", {}, {}, ctx)
    assert type(without_ir) is tuple
    assert without_ir == (row,)


def test_glyph_specs_wide_episode_cell_lines_round_trip_losslessly() -> None:
    from synth_code_plugins.glyph.specs import _wide_episode

    ctx = RenderContext(Density.FULL, 120, 24, None)
    rows = (".........", "..T...P..", "....Z....") + (".........",) * 6
    lines = _wide_episode(
        ctx,
        lead=(
            StyledLine("Episode 1", Style.HEADING),
            StyledLine("Score 0.94", Style.ADDED),
            StyledLine("step 9", Style.NORMAL),
        ),
        label=StyledLine("Map · step 9", Style.HEADING),
        rows=rows,
        sidebar=(StyledLine("Reward 0.94"), StyledLine("Spend $0.02")),
        lineage=(StyledLine("Recent lineage", Style.HEADING),),
    )
    assert any(isinstance(line, CellLine) for line in lines)
    _wire, decoded = _wire_round_trip(lines, limit=ctx.rows)
    assert decoded.lines == lines


def test_backend_process_exchange_allows_80kib_frame_ir_and_refuses_over_256kib(
    tmp_path,
) -> None:
    import sys

    from synth_code_plugins._sdk import backend_process

    assert backend_process._MAX_BYTES == 256 * 1024
    stdin_file = tmp_path / "in.json"
    stdin_file.write_text("{}", encoding="utf-8")

    # 80,145 B compact Craftax FrameIR payload passes cleanly under the 256 KiB cap.
    target_ok = 80_145
    overhead = len(b'{"version":1,"result":{"blob":""}}')
    pad_len = target_ok - overhead
    with stdin_file.open("rb") as inp:
        reply = backend_process._exchange(
            [
                sys.executable,
                "-c",
                f'import sys; sys.stdout.write(\'{{"version":1,"result":{{"blob":"\' + "x"*{pad_len} + \'"}}}}\')',
            ],
            {},
            tmp_path,
            inp,
            timeout=10.0,
        )
    assert len(reply["blob"]) == pad_len

    # 256 KiB + 1 byte is refused with response_size.
    with stdin_file.open("rb") as inp, pytest.raises(BackendRefused) as exc_info:
        backend_process._exchange(
            [
                sys.executable,
                "-c",
                f'import sys; sys.stdout.write("x" * {backend_process._MAX_BYTES + 1})',
            ],
            {},
            tmp_path,
            inp,
            timeout=10.0,
        )
    assert exc_info.value.code == "plugin_output_invalid"
    assert exc_info.value.stage == "read"
    assert exc_info.value.cause == "response_size"
