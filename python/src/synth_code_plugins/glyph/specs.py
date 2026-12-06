"""Bounded, declarative display choices for a folded Glyph source."""

from __future__ import annotations

import tomllib
from dataclasses import replace
from importlib.resources import files
from itertools import islice
from pathlib import Path

from synth_code.cells import wrap_cells
from synth_code.view import fit_cells
from synth_code.views import (
    Metric,
    Metrics,
    Pill,
    Progress,
    Series,
    Style,
    StyledLine,
)
from synth_code.views.model import CellLine
from synth_code.views.primitives import render_content

from synth_code_plugins._sdk.records import record, sequence, text
from synth_code_plugins._sdk.schemas import SchemaCatalog

__all__ = ["read_spec", "render_episode", "render_spec", "render_widgets"]

_FIELDS = sequence(text(256), 12)
_TIERS = ("48", "80", "96")
_WIDGETS = sequence({"enum": ["lanes", "craftax-map", "score-curve", "lineage"]}, 4)
_HILLCLIMB_FIELDS = frozenset(
    {"failures", "spend", "held-out", "subscription window", "rollouts completed"}
)
_SPEC_SCHEMA = record(
    ("name", "icon", "role", "pill", "tiers"),
    name=text(64),
    icon=text(4),
    role={"enum": [style.value for style in Style]},
    pill=_FIELDS,
    tiers=record(_TIERS, **dict.fromkeys(_TIERS, _FIELDS)),
    widgets=record(**dict.fromkeys(_TIERS, _WIDGETS)),
    overview={"type": "boolean"},
    focus={"enum": ["best-vs-seed"]},
    map_layout={"enum": ["episode"]},
)
_CATALOG = SchemaCatalog("glyph", {"view-spec": _SPEC_SCHEMA})
_MAX_SPEC_BYTES = 4096
_SPEC_NAME = "synth-code-view.toml"


def read_spec(path: Path, profile: str):
    """Use an explicitly attached sidecar or the named built-in profile."""
    directory = path if path.is_dir() else path.parent
    sidecar = directory / _SPEC_NAME
    if sidecar.is_file():
        with sidecar.open("rb") as stream:
            wire = stream.read(_MAX_SPEC_BYTES + 1)
    else:
        profiles = files(__package__).joinpath("views.toml").read_text(encoding="utf-8")
        profiles = tomllib.loads(profiles)
        spec = profiles[profile] if profile in profiles else profiles["job"]
        _CATALOG.encode("view-spec", str(path), spec, _MAX_SPEC_BYTES)
        return spec
    if len(wire) > _MAX_SPEC_BYTES:
        raise ValueError(f"Glyph view spec exceeds {_MAX_SPEC_BYTES} bytes: {sidecar}")
    spec = tomllib.loads(wire.decode("utf-8"))
    _CATALOG.encode("view-spec", str(path), spec, _MAX_SPEC_BYTES)
    return spec


def _tier(columns: int) -> str:
    return "96" if columns >= 96 else "80" if columns >= 80 else "48"


def _value(field: str, value: object) -> str:
    if value is None:
        return "?"
    if isinstance(value, float) and field.startswith("means "):
        return format(value, ".4g").replace("-", "−")
    return str(value)


def _measurement(value) -> str:
    return "?" if value is None else format(value, ".4g").replace("-", "−")


def _measurement_lines(line: StyledLine, columns: int):
    if fit_cells(line.text, columns) == line.text:
        yield line
        return
    fields = line.text.replace(", ", ",").split(" · ")
    compact = "  ".join(fields)
    if fit_cells(compact, columns) == compact:
        yield replace(line, text=compact)
        return
    for field in fields:
        for part in wrap_cells(field, columns):
            yield replace(line, text=part)


def _legacy_live_dev(progress) -> bool:
    return (
        progress.get("score_curve_kind") != "completed_validation"
        and progress.get("lifecycle") in {"running", "paused", "in_doubt"}
    )


def _best_against_seed(progress) -> StyledLine:
    best, seed = progress.get("best_score"), progress.get("seed_score")
    observed = progress.get("observed_dev")
    if _legacy_live_dev(progress):
        observed, best = best, None
    if best is None and observed is not None:
        return StyledLine(
            f"Current dev {_measurement(observed)} · Seed {_measurement(seed)}",
            Style.MUTED,
        )
    label = "Best"
    if best is None and progress.get("selected_dev") is not None:
        label, best = "Selected dev", progress["selected_dev"]
    best_text, seed_text = _measurement(best), _measurement(seed)
    delta = best - seed if best is not None and seed is not None else None
    style = Style.MUTED if delta is None else Style.NORMAL
    signed = _measurement(delta)
    if delta and best_text == seed_text:
        signed = "≈0"
    elif delta:
        style = Style.ADDED if delta > 0 else Style.ERROR
        if delta > 0:
            signed = "+" + signed
    return StyledLine(f"{label} {best_text} · Seed {seed_text} · Δ {signed}", style)


def _hillclimb_field(field: str, progress, columns: int) -> StyledLine:
    label = field.capitalize()
    value = progress.get(field.replace("-", "_").replace(" ", "_"))
    if field == "spend":
        micros = progress.get("spend_micros")
        if micros is None:
            return StyledLine("Spend ?", Style.MUTED)
        dollars, remainder = divmod(micros, 1_000_000)
        amount = f"${dollars}.{remainder:06d}".rstrip("0").rstrip(".")
        return StyledLine(f"Spend {amount}")
    if field == "held-out":
        if value is None:
            return StyledLine("Held-out Δ ? · CI ?", Style.MUTED)
        mean, low, high = (
            _measurement(value[key]) for key in ("mean_delta", "ci_low", "ci_high")
        )
        interval = "?" if "?" in (low, high) else f"[{low}, {high}]"
        pairs = _measurement(value["pairs"])
        return StyledLine(f"Held-out Δ {mean} · CI {interval} · n={pairs}")
    if field == "subscription window":
        if value is None:
            return StyledLine("Subscription window ?", Style.MUTED)
        used_percent = _measurement(value["used_percent"])
        used = "?" if used_percent == "?" else f"{used_percent}% used"
        reset = value["reset_at"] or "?"
        heading = "Window" if columns < 80 else "Subscription"
        return StyledLine(f"{heading} {used} · Reset {reset}")
    style = Style.MUTED if value is None else Style.NORMAL
    if field == "failures" and value:
        style = Style.ERROR
    return StyledLine(f"{label} {_measurement(value)}", style)


def _lineage(progress, context):
    rows = progress.get("lineage")
    if rows is None:
        yield StyledLine("Lineage ?", Style.MUTED)
        return
    if not rows:
        yield StyledLine("Lineage 0 decisions")
        return
    yield StyledLine("Recent lineage", Style.HEADING)
    for row in rows[-(2 if context.columns < 80 else 3) :]:
        candidate = (row["candidate"] or "?").removeprefix("sha256:")[:8]
        parent = (row["parent"] or "?").removeprefix("sha256:")[:8]
        decision = row["disposition"].replace("_", " ").capitalize()
        yield StyledLine(f"{parent} → {candidate} · {decision}")


def _score_curve(progress, context):
    curve = progress.get("score_curve")
    if progress.get("observed_dev_curve") and not curve:
        curve = progress["observed_dev_curve"]
        label = "Current dev curve"
    elif _legacy_live_dev(progress):
        label = "Current dev curve"
    elif progress.get("score_curve_kind") == "completed_validation":
        label = "Validation curve"
    else:
        label = "Score curve"
    if not curve or not any(item["score"] is not None for item in curve):
        yield StyledLine(f"{label} ?", Style.MUTED)
        return
    if len(curve) == 1:
        yield StyledLine(f"{label} · 1 point · {_measurement(curve[0]['score'])}")
        return
    ordered = sorted(curve, key=lambda item: item["seq"])
    yield from render_content(
        Series(label, tuple(item["score"] for item in ordered)), context
    )


def render_spec(data, context, *, compact: bool):
    """Keep the job identity and its reported state visible at every pane width."""
    spec = data["spec"]
    _CATALOG.encode("view-spec", data["run"], spec, _MAX_SPEC_BYTES)
    values = {item["name"]: item["value"] for item in data["metrics"]}
    title = f"{spec['icon']} {spec['name']}"
    role = Style(spec["role"])
    focus = spec.get("focus") == "best-vs-seed"
    progress = data.get("hillclimb") or {}
    fields = spec["pill"] if compact else spec["tiers"][_tier(context.columns)]
    if compact or not spec.get("overview", False):
        items = tuple(
            Metric(
                field.title(),
                "?" if (value := data.get(field, values.get(field))) is None else value,
            )
            for field in fields
        )
        if compact:
            summary = (
                _best_against_seed(progress).text
                if focus
                else " · ".join(f"{item.label} {item.value}" for item in items)
            )
            status = (progress.get("lifecycle") or "?") if focus else data["status"]
            content = Pill(f"{title} {summary}".rstrip(), status)
        else:
            content = Metrics(items)
        for index, line in enumerate(render_content(content, context)):
            yield StyledLine(line.text, role, line.key) if index == 0 else line
        return

    ended, planned = data["ended"], data["planned"]
    status = "Active" if data["running"] or data["queued"] else "Idle"
    if focus:
        lifecycle = progress.get("lifecycle")
        status = (
            lifecycle.replace("_", " ").capitalize()
            if lifecycle
            else ("Active" if data["running"] or data["queued"] else "?")
        )
    yield StyledLine(f"{title}  ·  {status}", role)
    if focus:
        yield from _measurement_lines(_best_against_seed(progress), context.columns)
    if focus and not planned:
        # An external observer may have native rollout totals but no Glyph
        # attempt receipts. Zero fold rows cannot establish native trial counts.
        yield StyledLine("Attempts ? · Running ? · Judged ?", Style.MUTED)
    else:
        ratio = f"Ended {ended}/{planned}"
        bar_width = min(32, max(0, context.columns - len(ratio) - 3))
        if planned and bar_width:
            filled = min(bar_width, ended * bar_width // planned)
            ratio += "   " + "━" * filled + "┄" * (bar_width - filled)
        completed = (
            planned
            and ended == planned
            and values.get("termination completed") == ended
        )
        yield StyledLine(ratio, Style.ADDED if completed else Style.NORMAL)
        activity = f"Running {data['running']} · Queued {data['queued']}"
        coverage = f"Judged {data['judged']} · Planned {planned}"
        counts = f"{activity} · {coverage}"
        if len(counts) <= context.columns:
            yield StyledLine(counts)
        else:
            yield StyledLine(activity)
            yield StyledLine(coverage)

    for field in fields:
        if field in {"ended", "planned", "running", "queued", "judged"}:
            continue
        if field in _HILLCLIMB_FIELDS:
            line = _hillclimb_field(field, progress, context.columns)
            if field == "held-out":
                yield from _measurement_lines(line, context.columns)
            else:
                yield line
            continue
        value = data.get(field, values.get(field))
        label = field.removeprefix("means ").capitalize()
        style = Style.NORMAL
        if field.startswith("means "):
            label = f"Mean {label.lower()}"
        elif field.startswith("termination "):
            label = field.removeprefix("termination ").capitalize()
            if field == "termination error" and value:
                style = Style.ERROR
        if value is None:
            style = Style.MUTED
        yield StyledLine(f"{label} {_value(field, value)}", style)


def _craftax_map(data, context):
    rows = data["map"]
    if not rows:
        yield StyledLine("Craftax map ?", Style.MUTED)
        return
    if len(rows) > context.rows or any(fit_cells(row, context.columns) != row for row in rows):
        yield StyledLine("Craftax map · pane too small", Style.MUTED)
        return
    # A map is a spatial observation, not a log. Never emit a partial grid.
    if len(rows) < context.rows and data["spec"].get("focus") == "best-vs-seed":
        lifecycle = (data.get("hillclimb") or {}).get("lifecycle")
        label = "Craftax map"
        if lifecycle in {"complete", "completed", "failed", "cancelled", "in_doubt"}:
            label += " · last observed"
        step = next(
            (item["value"] for item in data["metrics"] if item["name"] == "craftax map step"),
            None,
        )
        if step is not None:
            label += f" · step {step}"
        yield StyledLine(label, Style.HEADING)
    yield from (StyledLine(row) for row in rows)




def _wide_episode(context, lead, label, rows, sidebar, lineage):
    """Make each native map tile readable and group telemetry by purpose."""
    tile_styles = {
        ".": Style.MUTED,
        "T": Style.ADDED,
        "P": Style.SELECTED,
        "Z": Style.ERROR,
    }
    # The extra horizontal space depicts fixed cells of the same observed grid.
    # Each original symbol is still painted exactly once.
    facts = [line for line in sidebar if line.text]
    measurement = [
        line for line in facts if not line.text.startswith(("Spend", "Subscription", "Reset", "Window"))
    ]
    budget = [
        line for line in facts if line.text.startswith(("Spend", "Subscription", "Reset", "Window"))
    ]
    left_width = max(41, context.columns * 39 // 100)
    middle_width = max(30, (context.columns - left_width) // 2)
    right_width = context.columns - left_width - middle_width
    middle = [StyledLine("Rollout evidence", Style.HEADING), *measurement]
    right = [StyledLine("Budget", Style.HEADING), *budget]
    if len(middle) > 10 or len(right) > 10:
        return ()
    if fit_cells(label.text, left_width - 2) != label.text:
        return ()
    if any(fit_cells(line.text, middle_width - 2) != line.text for line in middle):
        return ()
    if any(fit_cells(line.text, right_width) != line.text for line in right):
        return ()

    titles = CellLine.compose(
        StyledLine(label.text.ljust(left_width), Style.HEADING),
        StyledLine(middle[0].text.ljust(middle_width), middle[0].style),
        right[0],
    )
    grid = []
    for index, row in enumerate(rows):
        tiles = tuple(StyledLine(f" {symbol} ", tile_styles.get(symbol, Style.NORMAL)) for symbol in row)
        measured = middle[index + 1] if index + 1 < len(middle) else StyledLine("")
        cost = right[index + 1] if index + 1 < len(right) else StyledLine("")
        grid.append(CellLine.compose(
            StyledLine("│", Style.MUTED),
            *tiles,
            StyledLine("│" + " " * (left_width - 29), Style.MUTED),
            StyledLine(measured.text.ljust(middle_width), measured.style),
            cost,
        ))
    if lead[1].style in {Style.ADDED, Style.ERROR}:
        objective_style = lead[1].style
    else:
        objective_style = Style.HEADING
    primary = CellLine.compose(
        StyledLine(lead[1].text, objective_style),
        StyledLine("  │  ", Style.MUTED),
        StyledLine(lead[2].text, Style.NORMAL),
    )
    intro = [lead[0], primary]
    if len(lead) == 5:
        intro.append(lead[3])
    display = (*intro, StyledLine(""), titles,
               StyledLine("┌" + "─" * 27 + "┐", Style.MUTED), *grid,
               StyledLine("└" + "─" * 27 + "┘", Style.MUTED), StyledLine(""), *lineage)
    return display if len(display) <= context.rows and all(
        fit_cells(line.text, context.columns) == line.text for line in display
    ) else ()


def render_episode(data, context):
    """Keep the result above the map and its run details beside it."""
    spec = data["spec"]
    tier = _tier(context.columns)
    widgets = spec.get("widgets", {}).get(tier, ())
    rows = data["map"]
    if (
        spec.get("map_layout") != "episode"
        or spec.get("focus") != "best-vs-seed"
        or "craftax-map" not in widgets
        or "lanes" in widgets
        or not _HILLCLIMB_FIELDS.issuperset(spec["tiers"][tier])
        or context.rows < 19
        or context.columns < 45
        or len(rows) != 9
        or any(len(row) != 9 or not (row.isascii() and row.isprintable()) for row in rows)
    ):
        return ()
    _CATALOG.encode("view-spec", data["run"], spec, _MAX_SPEC_BYTES)
    progress = data.get("hillclimb") or {}
    lifecycle = (progress.get("lifecycle") or "?").replace("_", " ").capitalize()
    objective = _best_against_seed(progress)
    best, seed = progress.get("best_score"), progress.get("seed_score")
    if not _legacy_live_dev(progress) and best is not None and seed is not None and best == seed:
        objective = StyledLine(f"Best {_measurement(best)} · Seed {_measurement(seed)} · No change")
    finished = progress.get("lifecycle") in {"complete", "completed"}
    lead = [
        StyledLine(f"{spec['icon']} {spec['name']} · {lifecycle}", Style(spec["role"])),
        StyledLine(objective.text, objective.style if objective.style != Style.MUTED else Style.NORMAL),
    ]
    fields = spec["tiers"][tier]
    if finished and "held-out" in fields:
        outcome = _hillclimb_field("held-out", progress, context.columns)
        lead.append(StyledLine(outcome.text, Style.HEADING if progress.get("held_out") else outcome.style))
    if "rollouts completed" in fields:
        lead.append(_hillclimb_field("rollouts completed", progress, context.columns))
    lead.append(StyledLine(""))

    sidebar_width = context.columns - 14
    sidebar_context = replace(context, columns=sidebar_width)
    sidebar = list(_score_curve(progress, sidebar_context)) if "score-curve" in widgets else []
    if "held-out" in fields and not finished:
        sidebar.append(_hillclimb_field("held-out", progress, sidebar_width))
    if data["planned"]:
        sidebar.extend((
            StyledLine(f"Ended {data['ended']}/{data['planned']} · Judged {data['judged']}"),
            StyledLine(f"Running {data['running']} · Queued {data['queued']}"),
        ))
    else:
        sidebar.extend((StyledLine("Attempts ? · Running ?"), StyledLine("Judged ?")))
    if "failures" in fields:
        sidebar.append(_hillclimb_field("failures", progress, sidebar_width))
    sidebar.append(StyledLine(""))
    if "spend" in fields:
        sidebar.append(_hillclimb_field("spend", progress, sidebar_width))
    if "subscription window" in fields:
        window = _hillclimb_field("subscription window", progress, context.columns)
        used, divider, reset = window.text.partition(" · ")
        sidebar.append(StyledLine(used, window.style))
        if divider:
            sidebar.append(StyledLine(reset, window.style))
    if len(sidebar) > 11 or any(fit_cells(line.text, sidebar_width) != line.text for line in sidebar):
        return ()

    label = next(_craftax_map(data, context))
    frame = ("┌─────────┐", *(f"│{row}│" for row in rows), "└─────────┘")
    sidebar.extend([StyledLine("")] * (len(frame) - len(sidebar)))
    map_lines = (
        StyledLine(
            f"{row}   {detail.text}" if detail.text else row,
            detail.style if detail.style in {Style.ADDED, Style.ERROR} else Style.NORMAL,
        )
        for row, detail in zip(frame, sidebar, strict=True)
    )
    lineage = tuple(_lineage(progress, context)) if "lineage" in widgets else ()
    if context.columns >= 99:
        wide = _wide_episode(context, lead, label, rows, sidebar, lineage)
        if wide:
            return wide
    display = (*lead, label, *map_lines, StyledLine(""), *lineage)
    return display if len(display) <= context.rows and all(
        fit_cells(line.text, context.columns) == line.text for line in display
    ) else ()


def _widget_lines(widget, data, context):
    progress = data.get("hillclimb") or {}
    if widget == "lanes":
        for field in ("ended", "running", "queued"):
            yield from render_content(Progress(field.title(), data[field], data["planned"]), context)
    elif widget == "score-curve":
        yield from _score_curve(progress, context)
    elif widget == "lineage":
        yield from _lineage(progress, context)
    elif widget == "craftax-map":
        yield from _craftax_map(data, context)


def render_widgets(data, context):
    widgets = data["spec"].get("widgets", {}).get(_tier(context.columns), ())
    remaining = context.rows
    for widget in widgets:
        viewport = replace(context, rows=remaining)
        lines = tuple(islice(_widget_lines(widget, data, viewport), remaining))
        yield from lines
        remaining -= len(lines)
        if not remaining:
            return
