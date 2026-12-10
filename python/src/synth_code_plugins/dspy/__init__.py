"""Live DSPy evaluation progress observed during compilation.

The source endpoint is the Glyph directory ``synth_code.dspy_callback.CompilationTrace`` writes;
the displayed state is the run's latest ``dspy:progress`` snapshot in Glyph's own fold.
"""
from synth_code.views import Card, Pill
from synth_glyph.cli import project

from synth_code_plugins._sdk.glyph_follow import GlyphSourceError, follow_glyph, latest_run_snapshot
from synth_code_plugins._sdk.pack import load_pack
from synth_code_plugins._sdk.records import COUNT, NUMBER, record, sequence, text
from synth_code_plugins._sdk.research_overview import (
    field,
    heading,
    observation,
    overview,
    series,
    value,
)


def present(view, fact, frame, selected):
    data = fact | frame
    if view == "dspy-pill":
        return Pill(data.get("program", "DSPy"), data.get("status", "Unknown"))
    return Card("DSPy compilation", (data.get("program", "Unknown"),))


def layout(data, ctx):
    yield heading(f"◇ DSPy  ·  {data.get('program', 'Compilation')}")
    yield field("Phase", data.get("status", "Unknown"))
    yield field("Evaluations", f"{value(data.get('ended'))} ended   {value(data.get('active'))} running")
    best = data.get("best_pct")
    yield field("Best validation", "—" if best is None else f"{value(best)}%")
    yield from series("Validation · %", [row.get("score_pct") for row in data.get("trials", ())], ctx)
    yield heading("Score    Evaluation · Module")
    for row in reversed(data.get("trials", ())):
        score = row.get("score_pct")
        measured = "—" if score is None else value(score) + "%"
        label = f"{measured:>6}   {row['status']} · {row['module']} · {row['id'][:8]}"
        yield observation(row, label, ctx.selected_key)
        if ctx.selected_key == row["id"]:
            yield field("Evaluation", row["id"])
            yield field("Elapsed", f"{value(row.get('elapsed_ms'))} ms")


WORKLOAD = "dspy"
PAYLOAD_BYTES_MAX = 32768
# The view's phase word for each run lifecycle the callback reports.
PHASES = {"running": "Compiling", "completed": "Complete", "failed": "Failed"}


def project_state(fold):
    """The ``dspy-state`` payload of one Glyph fold, or ``None`` before the first snapshot."""
    snapshot = latest_run_snapshot(fold, WORKLOAD, "DSPy compilation")
    if snapshot is None:
        return None
    phase = PHASES.get(snapshot.get("lifecycle"))
    if phase is None:
        raise GlyphSourceError("Unknown DSPy run lifecycle")
    columns = STATE["properties"]
    state = {key: value for key, value in snapshot.items() if key in columns}
    return state | {"run": fold["run_id"], "status": phase}


def follow(source, endpoint):
    follow_glyph(source, endpoint, lambda path: project_state(project(path)), label="DSPy",
                 payload_max=PAYLOAD_BYTES_MAX)


TRIAL = record(("id", "module", "status"), id=text(64), module=text(64), status=text(32),
               score_pct=NUMBER, elapsed_ms=COUNT)
STATE = record(("run", "program", "status", "trials", "ended", "active"), run=text(64), program=text(96),
               status=text(32), ended=COUNT, active=COUNT, best_pct=NUMBER, trials=sequence(TRIAL, 32))
PACK = load_pack(__name__, {"dspy-state": STATE, "trial-key": text(64)}, present, follow,
                 responsive=overview("dspy-compile", present, layout))
