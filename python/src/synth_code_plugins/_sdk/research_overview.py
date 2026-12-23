"""Terminal-width research summaries shared by the producer-specific panel adapters."""
from synth_code.cells import fit_cells, sanitize_text
from synth_code.views import Card, Pill, Series
from synth_code.views.model import Style, StyledLine
from synth_code.views.primitives import render_content


def value(number):
    if number is None:
        return "—"
    return f"{number:.4g}" if isinstance(number, float) else str(number)


def completion(done, total, width):
    label = f"{value(done)} / {value(total)}"
    if done is None or not total or not 0 <= done <= total:
        return label
    cells = 18 if width >= 76 else 10
    filled = round(cells * done / total)
    return f"{'━' * filled}{'┄' * (cells - filled)}  {label}"


def overview(view_id, present, layout):
    def responsive(view, fact, frame, ctx):
        if view != view_id:
            yield from render_content(present(view, fact, frame, ctx.selected_key), ctx)
            return
        for text, style, key in layout(fact | frame, ctx):
            yield StyledLine(fit_cells(sanitize_text(text), ctx.columns), style, key)
    return responsive


def heading(text):
    return text, Style.HEADING, None


def field(label, content):
    return f"{label}  {content}", Style.NORMAL, None


def observation(row, label, selected):
    status = str(row.get("status", "")).lower()
    style = Style.SELECTED if row["id"] == selected else (
        Style.ERROR if status in {"failed", "error", "errored"} else Style.NORMAL)
    return label, style, row["id"]


def series(label, values, ctx):
    if values:
        for line in render_content(Series(label, tuple(values)), ctx):
            yield line.text, line.style, None
