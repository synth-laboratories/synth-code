"""An upstream gepa-ai optimization, followed live from its Glyph directory (SYN-6630).

The source endpoint is the Glyph directory ``synth_code.gepa_ai_trace.OptimizationTrace`` writes;
the displayed state is the run's latest ``gepa-ai:progress`` snapshot (the ``gepa-ai-state``
payload). Independent of Hillclimb: no spend, rollouts or paired-world fields.
"""

from __future__ import annotations

from pathlib import Path

from synth_code.cells import fit_cells, sanitize_text
from synth_code.gepa_ai_glyph import CALLBACK_KIND, candidate_key, proposal_key
from synth_code.gepa_ai_receipts import Callback
from synth_code.gepa_ai_state import encoded_size
from synth_code.limits import LIMITS
from synth_code.views import Card, Pill, Style, StyledLine
from synth_code.views.primitives import render_content
from synth_glyph.cli import project

from synth_code_plugins._sdk.glyph_follow import (
    GlyphSourceError,
    follow_glyph,
    latest_run_snapshot,
)
from synth_code_plugins._sdk.optimizer_render import (
    _format_held_out,
    _measurement,
    _render_diff_section,
    _short_id,
    _wrap_line,
    render_gepa_ai_evidence_sections,
    render_gepa_ai_field,
    render_gepa_ai_frontier,
)
from synth_code_plugins._sdk.pack import load_pack
from synth_code_plugins._sdk.records import COUNT, NUMBER, record, sequence, text

WORKLOAD = "gepa-ai"
LABEL = "gepa-ai optimization"
PAYLOAD_BYTES_MAX = 32768
RUN_VIEW = "gepa-ai-run"
CANDIDATE_VIEW = "gepa-ai-candidate"
# The panel's phase word for each run lifecycle the producer reports.
PHASES = {"running": "Optimizing", "evaluating": "Evaluating held-out", "completed": "Complete", "failed": "Failed"}
_TEXT = LIMITS.gepa_ai_state_text_chars
_SETTLES_PROPOSAL = frozenset({Callback.CANDIDATE_REJECTED, Callback.ERROR})
# What each settling callback says of its candidate.
_DECIDED = {Callback.CANDIDATE_ACCEPTED: "Accepted", Callback.CANDIDATE_REJECTED: "Rejected", Callback.ERROR: "Error"}


def project_state(path: Path):
    """The ``gepa-ai-state`` payload of one Glyph directory, or ``None`` before the first snapshot."""
    fold = project(path)
    snapshot = latest_run_snapshot(fold, WORKLOAD, LABEL)
    if snapshot is None:
        return None
    lifecycle = snapshot.get("lifecycle")
    if lifecycle not in ("running", "completed", "failed"):
        raise GlyphSourceError("Unknown gepa-ai run lifecycle")
    state = {key: value for key, value in snapshot.items() if key in STATE["properties"]}
    state["producer"] = _producer(fold["records"][fold["run_id"]]["body"].get("upstream"))
    decided = _deciding_callbacks(fold)
    state["lineage"] = [row | {"receipt": decided.get(row["candidate"])} for row in state.get("lineage", ())]
    # A running producer's own phase (optimizing or held-out) stands; a terminal lifecycle wins.
    phase = state.get("phase") if lifecycle == "running" else lifecycle
    state |= {"run": fold["run_id"], "phase": phase, "status": PHASES.get(phase, "Unknown")}
    # The producer filled the byte bound without these receipts, so the oldest rows make room.
    while encoded_size(state) > PAYLOAD_BYTES_MAX and state["lineage"]:
        state["lineage"] = state["lineage"][1:]
    return state


def _producer(upstream) -> str | None:
    """The upstream build the recorder named, such as ``gepa 0.1.4 · 3f160c295000``."""
    if not isinstance(upstream, dict) or not upstream.get("version"):
        return None
    commit = upstream.get("commit")
    return f"{upstream['package']} {upstream['version']}" + (f" · {commit[:12]}" if commit else "")


def _deciding_callbacks(fold) -> dict[str, str]:
    """The upstream callback that settled each candidate, by the receipt cursor the producer kept."""
    decided = {}
    for row in fold["extensions"]:
        if row["kind"] != CALLBACK_KIND:
            continue
        callback, event = row["body"]["callback"], row["body"]["event"]
        if callback == Callback.CANDIDATE_ACCEPTED:
            key = candidate_key(event["new_candidate_idx"])
        elif callback in _SETTLES_PROPOSAL:
            key = proposal_key(event["iteration"])
        else:
            continue
        decided[key] = f"{_DECIDED[callback]} · receipt {row['body']['cursor']}"
    return decided


def follow(source, endpoint):
    follow_glyph(source, endpoint, project_state, label=LABEL, payload_max=PAYLOAD_BYTES_MAX)


def present(view, fact, frame, selected):
    data = fact | frame
    if view == "gepa-ai-pill":
        best = data.get("valset_best")
        tail = "" if best is None else f" · best {_measurement(best)}"
        return Pill(data.get("target", "gepa-ai"), f"{data.get('status', 'Unknown')}{tail}")
    return Card("gepa-ai optimization", (data.get("target", "Unknown"),))


def _line(text, style=Style.NORMAL, key=None):
    return StyledLine(text, style, key)


def _run_lines(data, ctx):
    columns = ctx.columns
    yield _line(f"◇ gepa-ai  ·  {data.get('target', 'optimization')}  ·  {data.get('lever', '')}", Style.HEADING)
    yield from _wrap_line(_line(f"Producer {data.get('producer') or 'unavailable'}", Style.MUTED), columns)
    style = Style.ERROR if data.get("phase") == "failed" else Style.NORMAL
    yield from _wrap_line(_line(f"Phase  {data.get('status', 'Unknown')}", style), columns)
    seed, best = data.get("seed_score"), data.get("valset_best")
    yield from _wrap_line(
        _line(f"Validation  seed {_measurement(seed)} · best {_measurement(best)} · latest "
              f"{_measurement(data.get('valset_latest'))}"),
        columns,
    )
    for field in ("evaluations", "active candidates", "splits"):
        yield from render_gepa_ai_field(field, data, columns)
    yield from _wrap_line(_format_held_out(data.get("held_out"), data.get("phase")), columns)
    failures = data.get("failures") or 0
    if failures:
        yield from _wrap_line(_line(f"Invalid evaluations {failures}", Style.WARNING), columns)
    yield from render_gepa_ai_frontier(data, ctx)
    lineage = data.get("lineage") or ()
    if lineage:
        yield _line("Proposals", Style.HEADING)
    for row in reversed(lineage):
        key = row["candidate"]
        disposition = row["disposition"]
        style = (
            Style.SELECTED if key == ctx.selected_key
            else Style.ADDED if disposition == "accepted"
            else Style.ERROR if disposition in ("rejected", "invalid")
            else Style.NORMAL
        )
        parent = _short_id(row.get("parent")) if row.get("parent") else "?"
        score = row.get("candidate_score")
        yield from _wrap_line(
            _line(f"{_short_id(key)} · {disposition} · {parent} → {_short_id(key)} · "
                  f"{'no score' if score is None else _measurement(score)}", style, key),
            columns,
        )


def _candidate_lines(data, ctx):
    selected = ctx.selected_key
    if not selected:
        yield _line("No candidate selected", Style.MUTED)
        return
    matched = next((row for row in (data.get("lineage") or ()) if row["candidate"] == selected), None)
    yield _line(f"Candidate {_short_id(selected)}", Style.HEADING)
    if matched is not None:
        yield from _wrap_line(_line(f"{matched['disposition']} · {matched['reason'][:_TEXT]}"), ctx.columns)
        receipt = matched.get("receipt")
        evidence = f"Evidence · {receipt}" if receipt else "Evidence unavailable"
        yield from _wrap_line(_line(evidence, Style.MUTED), ctx.columns)
        title = f"Policy diff · {_short_id(matched.get('parent'))} → {_short_id(selected)}"
        yield from _render_diff_section(title, matched.get("diff"), "Policy diff unavailable", ctx)
    else:
        yield from _render_diff_section("Policy diff", None, "Policy diff unavailable", ctx)
    yield from render_gepa_ai_evidence_sections(data, matched, selected, ctx)


def responsive(view, fact, frame, ctx):
    data = fact | frame
    if view == RUN_VIEW:
        lines = _run_lines(data, ctx)
    elif view == CANDIDATE_VIEW:
        lines = _candidate_lines(data, ctx)
    else:
        yield from render_content(present(view, fact, frame, ctx.selected_key), ctx)
        return
    for line in lines:
        yield StyledLine(fit_cells(sanitize_text(line.text), ctx.columns), line.style, line.key)


# Rows nest deeply; the gateway caps a schema at 384 nodes, so nested rows are typed objects
# here and bounded by the producer (``synth_code.gepa_ai_state``) and the payload byte bound.
_OBJECT = {"type": "object"}
_ROWS = {"type": "array", "items": _OBJECT}
_LINEAGE = record(
    ("candidate", "disposition", "reason", "diff"),
    parent={"type": ["string", "null"], "maxLength": 64},
    candidate=text(64),
    disposition=text(32),
    reason=text(_TEXT),
    parent_score=NUMBER,
    candidate_score=NUMBER,
    diff=sequence(text(_TEXT), LIMITS.gepa_ai_state_diff_lines),
    example_deltas={**_ROWS, "maxItems": LIMITS.gepa_ai_glyph_example_deltas_max},
    feedback=sequence(text(_TEXT), LIMITS.gepa_ai_glyph_feedback_rows),
    lineage_status=text(32),
    receipt={"type": ["string", "null"], "maxLength": 64},
)
STATE = record(
    ("run", "target", "lever", "status", "phase"),
    run=text(64),
    target=text(_TEXT),
    lever=text(_TEXT),
    status=text(32),
    phase=text(32),
    producer={"type": ["string", "null"], "maxLength": _TEXT},
    cursor={"type": "integer"},
    iteration=COUNT,
    objective_name=text(64),
    seed_score=NUMBER,
    valset_best=NUMBER,
    valset_latest=NUMBER,
    incumbent={"type": ["object", "null"]},
    active_candidates=COUNT,
    eval_budget=record(("used", "total"), used=COUNT, total=COUNT),
    splits=record(
        ("present", "missing"),
        train=text(64),
        validation=text(64),
        held_out=text(64),
        present=sequence(text(64), 3),
        missing=sequence(text(64), 3),
    ),
    frontier={**_ROWS, "maxItems": LIMITS.gepa_ai_glyph_frontier_rows},
    score_curve={**_ROWS, "maxItems": LIMITS.gepa_ai_glyph_curve_points},
    lineage=sequence(_LINEAGE, LIMITS.gepa_ai_state_lineage_rows),
    failures=COUNT,
    failed_attempts={**_ROWS, "maxItems": LIMITS.gepa_ai_state_failed_rows},
    held_out={"type": ["object", "null"]},
    reason=text(LIMITS.glyph_progress_reason_chars),
)
PACK = load_pack(
    __name__,
    {"gepa-ai-state": STATE, "candidate-key": text(64)},
    present,
    follow,
    responsive=responsive,
)
