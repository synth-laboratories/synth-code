"""Bounded, declarative display choices for a folded Glyph source."""

from __future__ import annotations

import os
import stat
import tomllib
from dataclasses import replace
from hashlib import sha256
from importlib.resources import files
from itertools import islice
from pathlib import Path

from synth_code.cells import wrap_cells
from synth_code.view import fit_cells
from synth_code.views import (
    Diff,
    DiffKind,
    DiffLine,
    Metric,
    Metrics,
    Pill,
    Progress,
    Series,
    Style,
    StyledLine,
)
from synth_code.views.model import CellLine
from synth_code.views.primitives import render_content, tier_width

from synth_code_plugins._sdk.records import record, sequence, text
from synth_code_plugins._sdk.schemas import SchemaCatalog

from .optimizer_views import (
    GEPA_AI_EXTRA_FIELDS,
    render_gepa_ai_evidence_sections,
    render_gepa_ai_field,
    render_gepa_ai_frontier,
)

__all__ = [
    "INSPECT_HINT", "promotion_recommendation", "read_locked_spec", "read_spec", "render_episode",
    "render_evidence", "render_inspect_hint", "render_spec", "render_widgets",
]

_FIELDS = sequence(text(256), 12)
_TIERS = ("48", "80", "96")
_WIDGETS = sequence(
    {
        "enum": [
            "lanes",
            "craftax-map",
            "score-curve",
            "lineage",
            "frontier",
            "project-timeline",
            "critic-review",
            "experiment-ledger",
            "swarm-dock",
            "cross-member-frontier",
            "report-feed",
            "provider-health",
        ]
    },
    4,
)
_HILLCLIMB_FIELDS = frozenset(
    {"failures", "in flight", "spend", "held-out", "subscription window", "rollouts completed"}
)
# AR-single/AR-swarm foci ship with the `autoresearch` release feature (v0.0.4, SYN-6466); a
# release without it refuses a sidecar spec that names them.
_AR_FOCI: tuple[str, ...] = ()
_SPEC_SCHEMA = record(
    ("name", "icon", "role", "pill", "tiers"),
    name=text(64),
    icon=text(4),
    role={"enum": [style.value for style in Style]},
    pill=_FIELDS,
    tiers=record(_TIERS, **dict.fromkeys(_TIERS, _FIELDS)),
    widgets=record(**dict.fromkeys(_TIERS, _WIDGETS)),
    overview={"type": "boolean"},
    focus={"enum": ["best-vs-seed", *_AR_FOCI]},
    map_layout={"enum": ["episode"]},
    inspect_hint={"type": "boolean"},
)
_CATALOG = SchemaCatalog("glyph", {"view-spec": _SPEC_SCHEMA})
_MAX_SPEC_BYTES = 4096
_SPEC_NAME = "synth-code-view.toml"
INSPECT_HINT = "↑↓ select · Enter inspect"


def read_locked_spec(directory: Path, expected_sha256: str) -> bytes:
    """Read the regular workspace file that the approval digest names."""
    descriptor = os.open(directory / _SPEC_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("Glyph view spec is not a regular file")
        data = stream.read(_MAX_SPEC_BYTES + 1)
    if len(data) > _MAX_SPEC_BYTES or sha256(data).hexdigest() != expected_sha256:
        raise ValueError("Glyph view spec does not match the approved digest")
    return data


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


def _tier(context) -> str:
    """The layout tier for the width the host names (terminal width in the full-screen viewer)."""
    columns = tier_width(context)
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
    # Pack whole fields per row so a long held-out interval costs no extra map row.
    row = ""
    for field in fields:
        for part in wrap_cells(field, columns):
            packed = f"{row}  {part}" if row else part
            if fit_cells(packed, columns) == packed:
                row = packed
                continue
            if row:
                yield replace(line, text=row)
            row = part
    if row:
        yield replace(line, text=row)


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
        comparison = f" · Seed {_measurement(seed)}" if seed is not None else ""
        return StyledLine(
            f"Current dev {_measurement(observed)}{comparison}",
            Style.MUTED,
        )
    label = "Best"
    if best is None and progress.get("selected_dev") is not None:
        label, best = "Selected dev", progress["selected_dev"]
    if best is None:
        return StyledLine("Development score unavailable", Style.MUTED)
    if seed is None:
        return StyledLine(f"{label} {_measurement(best)}", Style.MUTED)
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


def _policy(progress, columns: int) -> str | None:
    paired = progress.get("paired_policies")
    if paired is None:
        return None
    selected = paired["selected"]
    digest = selected.removeprefix("sha256:")
    if digest != selected and len(digest) > 8:
        selected = f"{digest[:8]}…"
    label = f"Policy {selected}"
    if fit_cells(label, columns) == label:
        return label
    return fit_cells(label, columns - 1) + "…"


def promotion_recommendation(paired) -> str:
    """`promote` when the paired CI clears zero, `keep` when a CI exists and does not, and
    `undecided` when no CI was claimed (absent, or too few pairs): never synthesize one."""
    low, high = paired.get("ci_low"), paired.get("ci_high")
    if low is None or high is None:
        return "undecided"
    return "promote" if low > 0 else "keep"


_RECOMMENDATION_LABELS = {
    "promote": "Recommend promote candidate",
    "keep": "Recommend keep seed",
    "undecided": "No recommendation · no CI",
}


def _recommendation(paired) -> str | None:
    if paired is None:
        return None
    return _RECOMMENDATION_LABELS[promotion_recommendation(paired)]


def _short_id(value: str | None) -> str:
    if not value:
        return "?"
    digest = value.removeprefix("sha256:")
    if digest != value and len(digest) > 8:
        return f"{digest[:8]}…"
    if len(value) > 16:
        return f"{value[:12]}…"
    return value


def _signed_delta(delta: float | None) -> tuple[str, Style]:
    if delta is None:
        return "?", Style.MUTED
    formatted = _measurement(delta)
    if delta > 0:
        return "+" + formatted, Style.ADDED
    if delta < 0:
        return formatted, Style.ERROR
    return formatted, Style.NORMAL


def _matchup_key(incumbent, challenger) -> str | None:
    """The incumbent (else challenger) id, so the matchup row can open the inspector."""
    for side in (incumbent, challenger):
        key = side.get("id") if isinstance(side, dict) else None
        if isinstance(key, str) and key:
            return key
    return None


def _incumbent_vs_challenger(progress) -> StyledLine | None:
    incumbent = progress.get("incumbent")
    challenger = progress.get("challenger")
    if not isinstance(incumbent, dict) and not isinstance(challenger, dict):
        return None
    parts = []
    inc_score = incumbent.get("score") if isinstance(incumbent, dict) else None
    chg_score = challenger.get("score") if isinstance(challenger, dict) else None
    if isinstance(incumbent, dict):
        parts.append(f"Incumbent {_short_id(incumbent.get('id'))} {_measurement(inc_score)}")
    if isinstance(challenger, dict):
        parts.append(f"Challenger {_short_id(challenger.get('id'))} {_measurement(chg_score)}")
    style = Style.NORMAL
    if inc_score is not None and chg_score is not None:
        signed, style = _signed_delta(chg_score - inc_score)
        parts.append(f"Δ {signed}")
    elif inc_score is None and chg_score is None:
        style = Style.MUTED
    return StyledLine(" · ".join(parts), style, _matchup_key(incumbent, challenger))


def _hillclimb_field(field: str, progress, columns: int) -> StyledLine:
    label = field.capitalize()
    value = progress.get(field.replace("-", "_").replace(" ", "_"))
    if field == "spend":
        spend_state = progress.get("spend_state")
        unpriced = progress.get("unpriced_ops")
        micros = progress.get("spend_micros")
        if spend_state == "in_doubt" or (micros is None and progress.get("lifecycle") == "in_doubt"):
            return StyledLine("Spend in doubt", Style.WARNING)
        if spend_state == "unknown" or (isinstance(unpriced, int) and unpriced > 0):
            if isinstance(unpriced, int) and unpriced > 0:
                return StyledLine(f"Spend unknown ({unpriced} unpriced ops)", Style.WARNING)
            return StyledLine("Spend unknown", Style.WARNING)
        if micros is None:
            return StyledLine("Spend unavailable", Style.MUTED)
        dollars, remainder = divmod(micros, 1_000_000)
        amount = f"${dollars}.{remainder:06d}".rstrip("0").rstrip(".")
        return StyledLine(f"Spend {amount}")
    if field == "in flight":
        if value is None:
            return StyledLine("In flight ?", Style.MUTED)
        return StyledLine(f"In flight {_measurement(value)}")
    if field == "held-out":
        if value is None:
            waiting = progress.get("lifecycle") in {"running", "paused", "queued"}
            return StyledLine(
                "Held-out evaluation pending" if waiting else "Held-out result unavailable",
                Style.MUTED,
            )
        mean, low, high = (
            _measurement(value[key]) for key in ("mean_delta", "ci_low", "ci_high")
        )
        if "?" in (low, high):
            interval = "CI unavailable"
        elif value.get("ci_method") == "paired_t_95_gepa_live_v1":
            interval = f"95% paired t CI [{low}, {high}]"
        else:
            interval = f"CI [{low}, {high}] (method unavailable)"
        pairs = value["pairs"]
        coverage = f"{pairs} {'pair' if pairs == 1 else 'pairs'}" if pairs is not None else "Pair count unavailable"
        return StyledLine(f"Held-out Δ {mean} · {interval} · {coverage}")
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


def _warming_up(progress) -> bool:
    return (
        progress.get("lifecycle") in {"running", "queued", "paused"}
        and progress.get("rollouts_completed") == 0
    )


def _header_style(lifecycle: str | None, role: Style) -> Style:
    if lifecycle in {"in_doubt", "paused"}:
        return Style.WARNING
    if lifecycle == "failed":
        return Style.ERROR
    return role


def _header_line(
    title: str,
    status: str,
    lifecycle: str | None,
    phase: object,
    separator: str,
    columns: int,
    style: Style,
) -> StyledLine:
    base = f"{title}{separator}{status}"
    if isinstance(phase, str) and lifecycle != "completed":
        phase_label = phase.replace("_", " ").strip()
        if phase_label and phase_label.lower() != status.lower():
            candidate = f"{base} · {phase_label}"
            if fit_cells(candidate, columns) == candidate:
                return StyledLine(candidate, style)
    return StyledLine(base, style)


def _wrap_words(text: str, columns: int):
    if columns <= 0 or fit_cells(text, columns) == text:
        yield text
        return
    row = ""
    for word in text.split():
        for part in wrap_cells(word, columns):
            candidate = f"{row} {part}" if row else part
            if fit_cells(candidate, columns) == candidate:
                row = candidate
                continue
            if row:
                yield row
            row = part
    if row:
        yield row


def _lifecycle_reason(progress, columns: int):
    lifecycle = progress.get("lifecycle")
    reason = progress.get("reason")
    if (
        lifecycle not in {"in_doubt", "failed", "cancelled", "paused"}
        or not isinstance(reason, str)
        or not reason.strip()
    ):
        return
    style = Style.ERROR if lifecycle == "failed" else Style.WARNING
    for part in _wrap_words(f"Reason: {reason.strip()}", columns):
        yield StyledLine(part, style)


def _lineage(progress, context):
    rows = progress.get("lineage")
    if rows is None:
        label = "Lineage · pending" if _warming_up(progress) else "Lineage ?"
        yield StyledLine(label, Style.MUTED)
        return
    if not rows:
        yield StyledLine("Lineage 0 decisions")
        return
    yield StyledLine("Recent lineage", Style.HEADING)
    # By layout tier, so the full-screen viewer (terminal width minus chrome) at 80 columns
    # still lists three decisions.
    shown = 2 if _tier(context) == "48" else 3
    for index, row in list(enumerate(rows))[-shown:]:
        candidate = (row["candidate"] or "?").removeprefix("sha256:")[:8]
        parent = (row["parent"] or "?").removeprefix("sha256:")[:8]
        decision = row["disposition"].replace("_", " ").capitalize()
        row_key = row.get("candidate") or _decision_key(index)
        if row_key and row_key == context.selected_key:
            style = Style.SELECTED
        elif _rejected(row["disposition"]):
            style = Style.ERROR
        else:
            style = Style.NORMAL
        yield StyledLine(f"{parent} → {candidate} · {decision}", style, row_key)


# A decision without a candidate (e.g. a malformed proposal) is selected by its position in
# the append-only lineage; keying it by its parent would open a sibling decision instead.
_DECISION_KEY_PREFIX = "decision:"


def _decision_key(index: int) -> str:
    return f"{_DECISION_KEY_PREFIX}{index}"


def _rejected(disposition: str) -> bool:
    """A frontier decision that rejected or failed its candidate (shown in the error style)."""
    low = disposition.lower()
    return "reject" in low or "fail" in low or "malformed" in low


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
        suffix = " · pending" if _warming_up(progress) else " ?"
        yield StyledLine(f"{label}{suffix}", Style.MUTED)
        return
    if len(curve) == 1:
        yield StyledLine(f"{label} · 1 point · {_measurement(curve[0]['score'])}")
        return
    ordered = sorted(curve, key=lambda item: item["seq"])
    known = [item["score"] for item in ordered if item["score"] is not None]
    # The chart prints its range as raw floats; show it at the precision of every other score.
    raw_range = f"{min(known)} … {max(known)}"
    for line in render_content(Series(label, tuple(item["score"] for item in ordered)), context):
        if line.text == raw_range:
            line = replace(line, text=f"{_measurement(min(known))} … {_measurement(max(known))}")
        yield line


def render_spec(data, context, *, compact: bool):
    """Keep the job identity and its reported state visible at every pane width."""
    spec = data["spec"]
    _CATALOG.encode("view-spec", data["run"], spec, _MAX_SPEC_BYTES)
    values = {item["name"]: item["value"] for item in data["metrics"]}
    title = f"{spec['icon']} {spec['name']}"
    role = Style(spec["role"])
    focus = spec.get("focus") == "best-vs-seed"
    progress = data.get("hillclimb") or {}
    fields = spec["pill"] if compact else spec["tiers"][_tier(context)]
    lifecycle = progress.get("lifecycle")
    rollout_count = progress.get("rollouts_completed")
    rollouts = f"Rollouts completed {rollout_count}" if rollout_count is not None else None
    policy = _policy(progress, context.columns)
    recommendation = _recommendation(progress.get("held_out"))
    if compact and "held-out" in fields and lifecycle == "completed":
        result = _hillclimb_field("held-out", progress, context.columns)
        summary = f"Completed · {result.text}"
        with_title = f"{title} · {summary}"
        if fit_cells(with_title, context.columns) == with_title:
            summary = with_title
        details = " · ".join(filter(None, (recommendation, policy, rollouts if not data["planned"] else None)))
        if context.rows > 1:
            yield StyledLine(summary, role)
            if details:
                yield StyledLine(details)
            return
        for detail in (recommendation, policy, rollouts if not data["planned"] else None):
            if detail is not None:
                combined = f"{summary} · {detail}"
                if fit_cells(combined, context.columns) == combined:
                    summary = combined
        yield StyledLine(summary, role)
        return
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
                (rollouts or _best_against_seed(progress).text)
                if focus
                else " · ".join(f"{item.label} {item.value}" for item in items)
            )
            status = (lifecycle or "waiting") if focus else data["status"]
            label = f"{title} · {summary}" if focus else f"{title} {summary}".rstrip()
            content = Pill(label, status)
        else:
            content = Metrics(items)
        lead_style = _header_style(lifecycle, role) if focus else role
        for index, line in enumerate(render_content(content, context)):
            yield StyledLine(line.text, lead_style, line.key) if index == 0 else line
        return

    ended, planned = data["ended"], data["planned"]
    status = "Active" if data["running"] or data["queued"] else "Idle"
    if focus:
        status = (
            lifecycle.replace("_", " ").capitalize()
            if lifecycle
            else ("Active" if data["running"] or data["queued"] else "Waiting")
        )
        yield _header_line(
            title,
            status,
            lifecycle,
            progress.get("phase"),
            "  ·  ",
            context.columns,
            _header_style(lifecycle, role),
        )
        yield from _lifecycle_reason(progress, context.columns)
    else:
        yield StyledLine(f"{title}  ·  {status}", role)
    external = focus and not planned
    final_result = external and lifecycle == "completed" and "held-out" in fields
    if final_result:
        yield from _measurement_lines(
            _hillclimb_field("held-out", progress, context.columns), context.columns
        )
        if recommendation is not None:
            yield StyledLine(recommendation)
    details = " · ".join(filter(None, (policy, rollouts if external else None)))
    if details:
        yield from _measurement_lines(StyledLine(details), context.columns)
    if focus:
        matchup = _incumbent_vs_challenger(progress)
        if matchup is not None:
            yield from _measurement_lines(matchup, context.columns)
        else:
            yield from _measurement_lines(_best_against_seed(progress), context.columns)
    if not external:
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
        if field == "held-out" and final_result:
            continue
        if field == "rollouts completed" and external and rollouts is not None:
            continue  # already on the details line above
        if field in GEPA_AI_EXTRA_FIELDS:
            yield from render_gepa_ai_field(field, progress, context.columns)
            continue
        if field in _HILLCLIMB_FIELDS:
            if field == "subscription window" and progress.get("subscription_window") is None:
                continue
            line = _hillclimb_field(field, progress, context.columns)
            if field in {"held-out", "spend", "subscription window"}:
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




# Columns the episode layout reserves beside the sidebar (map frame and gutter).
_EPISODE_SIDEBAR_INSET = 14


def _wide_episode(context, lead, label, rows, sidebar, lineage, progress=None, widgets=()):
    """Make each native map tile readable and group telemetry by purpose."""
    tile_styles = {
        ".": Style.MUTED,
        "T": Style.ADDED,
        "P": Style.SELECTED,
        "Z": Style.ERROR,
    }
    # The extra horizontal space depicts fixed cells of the same observed grid.
    # Each original symbol is still painted exactly once.
    left_width = max(40, context.columns * 39 // 100)
    middle_width = max(30, (context.columns - left_width) // 2)
    right_width = context.columns - left_width - middle_width
    if right_width < 20:
        return ()

    label_text = label.text
    if fit_cells(label_text, left_width - 2) != label_text:
        label_text = label_text.replace(" · last observed", "")
        if fit_cells(label_text, left_width - 2) != label_text:
            return ()

    facts = [line for line in sidebar if line.text]
    raw_measurement = [
        line for line in facts if not line.text.startswith(("Spend", "Subscription", "Reset", "Window"))
    ]
    raw_budget = [
        line for line in facts if line.text.startswith(("Spend", "Subscription", "Reset", "Window"))
    ]
    if progress is not None and "score-curve" in widgets:
        curve_lines = list(_score_curve(progress, replace(context, columns=middle_width - 2)))
        raw_measurement = [*curve_lines, *raw_measurement]

    middle = [StyledLine("Rollout evidence", Style.HEADING)]
    for line in raw_measurement:
        middle.extend(_measurement_lines(line, middle_width - 2))
    right = [StyledLine("Budget", Style.HEADING)]
    for line in raw_budget:
        if fit_cells(line.text, right_width) != line.text and " (" in line.text:
            head, _, tail = line.text.partition(" (")
            right.extend(_measurement_lines(replace(line, text=head), right_width))
            right.extend(_measurement_lines(replace(line, text=f"({tail}"), right_width))
        else:
            right.extend(_measurement_lines(line, right_width))
    if len(middle) > 10 or len(right) > 10:
        return ()
    if any(fit_cells(line.text, middle_width - 2) != line.text for line in middle):
        return ()
    if any(fit_cells(line.text, right_width) != line.text for line in right):
        return ()

    titles = CellLine.compose(
        StyledLine(label_text.ljust(left_width), Style.HEADING),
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

    non_empty_lead = [line for line in lead if line.text]
    if len(non_empty_lead) >= 3:
        if non_empty_lead[1].style in {Style.ADDED, Style.ERROR}:
            objective_style = non_empty_lead[1].style
        else:
            objective_style = Style.HEADING
        primary = CellLine.compose(
            StyledLine(non_empty_lead[1].text, objective_style),
            StyledLine("  │  ", Style.MUTED),
            StyledLine(non_empty_lead[2].text, Style.NORMAL),
        )
        if fit_cells(primary.text, context.columns) == primary.text:
            intro = [non_empty_lead[0], primary, *non_empty_lead[3:]]
        else:
            intro = [non_empty_lead[0]]
            for item in non_empty_lead[1:]:
                intro.extend(_measurement_lines(item, context.columns))
    else:
        intro = []
        for item in non_empty_lead:
            intro.extend(_measurement_lines(item, context.columns))

    base = (
        *intro,
        StyledLine(""),
        titles,
        StyledLine("┌" + "─" * 27 + "┐", Style.MUTED),
        *grid,
        StyledLine("└" + "─" * 27 + "┘", Style.MUTED),
    )
    shown_lineage = lineage
    if shown_lineage and len(base) + 1 + len(shown_lineage) > context.rows:
        available = context.rows - len(base) - 1
        if available >= 2:
            shown_lineage = (shown_lineage[0], *shown_lineage[-(available - 1) :])
        else:
            shown_lineage = ()
    display = (*base, StyledLine(""), *shown_lineage) if shown_lineage else base
    return display if len(display) <= context.rows and all(
        fit_cells(line.text, context.columns) == line.text for line in display
    ) else ()


def render_episode(data, context):
    """Keep the result above the map and its run details beside it."""
    spec = data["spec"]
    tier = _tier(context)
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
    raw_lifecycle = progress.get("lifecycle")
    lifecycle = (raw_lifecycle or "?").replace("_", " ").capitalize()
    matchup = _incumbent_vs_challenger(progress)
    objective = matchup if matchup is not None else _best_against_seed(progress)
    best, seed = progress.get("best_score"), progress.get("seed_score")
    if matchup is None and not _legacy_live_dev(progress) and best is not None and seed is not None and best == seed:
        objective = StyledLine(f"Best {_measurement(best)} · Seed {_measurement(seed)} · No change")
    finished = raw_lifecycle in {"complete", "completed"}
    lead = [
        _header_line(
            f"{spec['icon']} {spec['name']}",
            lifecycle,
            raw_lifecycle,
            progress.get("phase"),
            " · ",
            context.columns,
            _header_style(raw_lifecycle, Style(spec["role"])),
        ),
        StyledLine(objective.text, objective.style if objective.style != Style.MUTED else Style.NORMAL),
    ]
    fields = spec["tiers"][tier]
    if finished and "held-out" in fields:
        outcome = _hillclimb_field("held-out", progress, context.columns)
        lead.append(StyledLine(outcome.text, Style.HEADING if progress.get("held_out") else outcome.style))
    policy = _policy(progress, context.columns)
    if policy is not None:
        lead.append(StyledLine(policy))
    if "rollouts completed" in fields:
        lead.append(_hillclimb_field("rollouts completed", progress, context.columns))
    lead.extend(_lifecycle_reason(progress, context.columns))
    lead.append(StyledLine(""))

    sidebar_width = context.columns - _EPISODE_SIDEBAR_INSET
    sidebar_context = replace(context, columns=sidebar_width)
    sidebar_curve = list(_score_curve(progress, sidebar_context)) if "score-curve" in widgets else []
    sidebar_facts: list[StyledLine] = []
    if "held-out" in fields and not finished:
        sidebar_facts.append(_hillclimb_field("held-out", progress, sidebar_width))
    if data["planned"]:
        sidebar_facts.extend((
            StyledLine(f"Ended {data['ended']}/{data['planned']} · Judged {data['judged']}"),
            StyledLine(f"Running {data['running']} · Queued {data['queued']}"),
        ))
    elif "in flight" in fields:
        sidebar_facts.append(_hillclimb_field("in flight", progress, sidebar_width))
    if "failures" in fields:
        sidebar_facts.append(_hillclimb_field("failures", progress, sidebar_width))
    sidebar_facts.append(StyledLine(""))
    if "spend" in fields:
        sidebar_facts.append(_hillclimb_field("spend", progress, sidebar_width))
    if "subscription window" in fields and progress.get("subscription_window") is not None:
        window = _hillclimb_field("subscription window", progress, context.columns)
        used, divider, reset = window.text.partition(" · ")
        sidebar_facts.append(StyledLine(used, window.style))
        if divider:
            sidebar_facts.append(StyledLine(reset, window.style))
    sidebar = [*sidebar_curve, *sidebar_facts]

    label = next(_craftax_map(data, context))
    lineage = tuple(_lineage(progress, context)) if "lineage" in widgets else ()
    if _tier(context) == "96":
        wide = _wide_episode(
            context, lead, label, rows, sidebar_facts, lineage, progress=progress, widgets=widgets
        )
        if wide:
            return wide
    if len(sidebar) > 11 or any(fit_cells(line.text, sidebar_width) != line.text for line in sidebar):
        return ()

    frame = ("┌─────────┐", *(f"│{row}│" for row in rows), "└─────────┘")
    sidebar.extend([StyledLine("")] * (len(frame) - len(sidebar)))
    map_lines = (
        StyledLine(
            f"{row}   {detail.text}" if detail.text else row,
            detail.style if detail.style in {Style.ADDED, Style.ERROR} else Style.NORMAL,
        )
        for row, detail in zip(frame, sidebar, strict=True)
    )
    display = (*lead, label, *map_lines, StyledLine(""), *lineage)
    return display if len(display) <= context.rows and all(
        fit_cells(line.text, context.columns) == line.text for line in display
    ) else ()


def _match_lineage(progress: dict, selected: str | None) -> dict | None:
    rows = progress.get("lineage") or []
    if not rows:
        return None
    if selected is None:
        return rows[-1]
    position = selected.removeprefix(_DECISION_KEY_PREFIX)
    if position != selected and position.isdecimal():
        index = int(position)
        return rows[index] if index < len(rows) else None
    for row in reversed(rows):
        if selected in {row.get("candidate"), row.get("trial_id"), row.get("rollout")}:
            return row
    if any(
        isinstance(item, dict) and item.get("id") == selected and item.get("parent") is None
        for item in (progress.get("frontier") or ())
    ):
        return None
    for row in reversed(rows):
        if selected == row.get("parent"):
            return row
    return None


def _policy_diff_lines(progress: dict, matched: dict | None, selected: str | None) -> list[str] | None:
    if matched and isinstance(matched.get("diff"), list) and matched["diff"]:
        return matched["diff"]
    target = (matched.get("candidate") if matched else None) or selected
    if not target:
        return None
    for item in progress.get("policy_diffs") or ():
        if isinstance(item, dict) and item.get("candidate") == target and item.get("diff"):
            return item["diff"]
    return None


def _parse_diff(title: str, raw_lines: list[str]) -> Diff:
    parsed = []
    for line in raw_lines:
        if line.startswith("+"):
            parsed.append(DiffLine(DiffKind.ADD, line[1:]))
        elif line.startswith("-"):
            parsed.append(DiffLine(DiffKind.REMOVE, line[1:]))
        elif line.startswith(" "):
            parsed.append(DiffLine(DiffKind.CONTEXT, line[1:]))
        else:
            parsed.append(DiffLine(DiffKind.CONTEXT, line))
    return Diff(title, tuple(parsed))


def _trial_map_lookup(data: dict, progress: dict, keys: tuple[str, ...]) -> tuple[str | None, dict | None]:
    if not keys:
        return None, None
    key_set = set(keys)
    for item in progress.get("trial_maps") or ():
        if isinstance(item, dict) and (item.get("trial") in key_set or item.get("rollout") in key_set):
            matched_key = item.get("trial") if item.get("trial") in key_set else item.get("rollout")
            return matched_key, item
    board_maps = data.get("trial_maps")
    if isinstance(board_maps, dict):
        for key in keys:
            if key in board_maps and isinstance(board_maps[key], dict):
                return key, board_maps[key]
    map_rollout = data.get("map_rollout")
    if map_rollout in key_set and data.get("map"):
        step = next(
            (item["value"] for item in data.get("metrics", ()) if item["name"] == "craftax map step"),
            None,
        )
        return map_rollout, {"rows": data["map"], "step": step, "rollout": map_rollout}
    return None, None


def render_evidence(data, context):
    """Structured optimizer evidence inspector for the selected trial, candidate, experiment, or worker."""
    spec_focus = (data.get("spec") or {}).get("focus")
    progress = data.get("hillclimb") or {}
    selected = context.selected_key
    matched = _match_lineage(progress, selected)
    trials = data.get("trials") or ()
    matched_trial = next((row for row in trials if selected and row.get("id") == selected), None)
    target_id = (
        selected
        or (matched.get("candidate") if matched else None)
        or (matched.get("parent") if matched else None)
        or (progress.get("paired_policies") or {}).get("selected")
    )
    heading_target = _short_id(target_id) if target_id else "latest"
    yield StyledLine(f"◇ Evidence · {heading_target}", Style.HEADING)
    yield from _lifecycle_reason(progress, context.columns)

    # 1. Frontier decision (keep/promote/reject + reason)
    yield StyledLine("Frontier decision", Style.HEADING)
    if matched is not None:
        disposition = matched["disposition"].replace("_", " ").capitalize()
        low_disp = matched["disposition"].lower()
        disp_style = (
            Style.ADDED
            if "accept" in low_disp or "promot" in low_disp
            else Style.ERROR
            if "reject" in low_disp or "fail" in low_disp
            else Style.NORMAL
        )
        parent_short = _short_id(matched.get("parent"))
        cand_short = _short_id(matched.get("candidate"))
        yield from _measurement_lines(
            StyledLine(f"{parent_short} → {cand_short} · {disposition}", disp_style),
            context.columns,
        )
        if matched.get("parent_score") is not None or matched.get("candidate_score") is not None:
            p_score = _measurement(matched.get("parent_score"))
            c_score = _measurement(matched.get("candidate_score"))
            yield from _measurement_lines(
                StyledLine(f"Parent score {p_score} · Candidate score {c_score}"),
                context.columns,
            )
        reason = matched.get("reason")
        if reason:
            yield from _measurement_lines(StyledLine(f"Reason: {reason}"), context.columns)
        else:
            yield StyledLine("Decision reason unavailable", Style.MUTED)
    elif matched_trial is not None:
        yield from _measurement_lines(
            StyledLine(f"Trial {_short_id(matched_trial['id'])} · {matched_trial['status']}"),
            context.columns,
        )
    else:
        yield StyledLine("Frontier decision unavailable", Style.MUTED)
    recommendation = _recommendation(progress.get("held_out"))
    if recommendation is not None:
        yield StyledLine(recommendation)

    # 2. Parent & candidate policy diff
    raw_diff = _policy_diff_lines(progress, matched, selected)
    if raw_diff:
        diff_title = (
            f"Policy diff · {_short_id(matched.get('parent'))} → {_short_id(matched.get('candidate'))}"
            if matched is not None
            else f"Policy diff · {heading_target}"
        )
        diff_ctx = replace(context, rows=max(context.rows, len(raw_diff) + 2))
        for diff_line in render_content(_parse_diff(diff_title, raw_diff), diff_ctx):
            if fit_cells(diff_line.text, context.columns) == diff_line.text:
                yield diff_line
            else:
                for part in wrap_cells(diff_line.text, context.columns):
                    yield StyledLine(part, diff_line.style)
    else:
        yield StyledLine("Policy diff", Style.HEADING)
        yield StyledLine("Policy diff unavailable", Style.MUTED)

    yield from render_gepa_ai_evidence_sections(progress, matched, selected, context)

    # 3. Per-world paired trials with delta & held-out CI
    yield StyledLine("Paired held-out trials", Style.HEADING)
    yield from _measurement_lines(
        _hillclimb_field("held-out", progress, context.columns), context.columns
    )
    paired_worlds = progress.get("paired_worlds") or ()
    if paired_worlds:
        for row in paired_worlds:
            world = row.get("world", "?")
            delta = row.get("delta")
            signed, style = _signed_delta(delta)
            parts = [f"World {world}"]
            if row.get("champion") is not None and row.get("seed") is not None:
                parts.append(f"champ {_measurement(row['champion'])} vs seed {_measurement(row['seed'])}")
            parts.append(f"Δ {signed}")
            yield from _measurement_lines(StyledLine(" · ".join(parts), style), context.columns)
        held_out = progress.get("held_out")
        total_pairs = held_out.get("pairs") if isinstance(held_out, dict) else None
        if isinstance(total_pairs, int) and total_pairs > len(paired_worlds):
            yield StyledLine(f"… {total_pairs - len(paired_worlds)} more paired worlds", Style.MUTED)
    else:
        yield StyledLine("Per-world paired trials unavailable", Style.MUTED)

    # 4. Failed attempt receipts / error summary
    yield StyledLine("Failed attempts", Style.HEADING)
    all_failed = progress.get("failed_attempts") or ()
    candidate_keys = {
        key for key in (
            selected,
            matched.get("candidate") if matched else None,
            matched.get("rollout") if matched else None,
            matched.get("trial_id") if matched else None,
        )
        if key
    }
    scoped_failed = (
        [
            row for row in all_failed
            if row.get("candidate") in candidate_keys or row.get("rollout") in candidate_keys
        ]
        if candidate_keys
        else []
    )
    shown_failed = scoped_failed if scoped_failed else list(all_failed)
    if shown_failed:
        if candidate_keys and not scoped_failed:
            yield from _measurement_lines(
                StyledLine("Run-wide failed attempts (none matched to selected trial)", Style.MUTED),
                context.columns,
            )
        for row in shown_failed:
            parts = []
            if row.get("candidate"):
                parts.append(_short_id(row["candidate"]))
            if row.get("world"):
                parts.append(f"world {row['world']}")
            parts.append(row["reason"])
            yield from _measurement_lines(StyledLine(" · ".join(parts), Style.ERROR), context.columns)
    elif progress.get("failures") == 0:
        yield StyledLine("No failed attempts recorded", Style.MUTED)
    elif isinstance(progress.get("failures"), int) and progress["failures"] > 0:
        yield StyledLine(f"{progress['failures']} failed attempts (receipts unavailable)", Style.WARNING)
    else:
        yield StyledLine("Failed attempt receipts unavailable", Style.MUTED)

    # 5. Matching Craftax rollout frame vs latest global map. A spec without a
    # Craftax map widget in any tier (e.g. an upstream gepa-ai text target) has
    # no map to inspect, so the section is omitted rather than shown unavailable.
    widgets = (data.get("spec") or {}).get("widgets")
    if isinstance(widgets, dict) and not any(
        "craftax-map" in tier for tier in widgets.values()
    ):
        return
    lookup_keys = tuple(
        dict.fromkeys(
            key for key in (
                selected,
                matched.get("rollout") if matched else None,
                matched.get("trial_id") if matched else None,
                matched.get("candidate") if matched else None,
            )
            if isinstance(key, str) and key
        )
    )
    matched_key, frame = _trial_map_lookup(data, progress, lookup_keys)
    if frame is not None and frame.get("rows"):
        map_rows = frame["rows"]
        label = f"Craftax map · trial {_short_id(matched_key)}"
        if frame.get("step") is not None:
            label += f" · step {frame['step']}"
        yield from _measurement_lines(StyledLine(label, Style.HEADING), context.columns)
        if any(fit_cells(row, context.columns) != row for row in map_rows):
            yield StyledLine("Craftax map · pane too small", Style.MUTED)
        else:
            yield from (StyledLine(row) for row in map_rows)
    elif data.get("map"):
        map_rows = data["map"]
        step = next(
            (item["value"] for item in data.get("metrics", ()) if item["name"] == "craftax map step"),
            None,
        )
        if selected:
            label = f"Craftax map · latest global map (unmatched to {_short_id(selected)})"
            label_style = Style.WARNING
        else:
            label = "Craftax map · latest global map"
            label_style = Style.HEADING
        if step is not None:
            label += f" · step {step}"
        yield from _measurement_lines(StyledLine(label, label_style), context.columns)
        if any(fit_cells(row, context.columns) != row for row in map_rows):
            yield StyledLine("Craftax map · pane too small", Style.MUTED)
        else:
            yield from (StyledLine(row) for row in map_rows)
    else:
        yield StyledLine("Craftax map unavailable", Style.MUTED)


def _widget_lines(widget, data, context):
    progress = data.get("hillclimb") or {}
    if widget == "lanes":
        for field in ("ended", "running", "queued"):
            yield from render_content(Progress(field.title(), data[field], data["planned"]), context)
    elif widget == "score-curve":
        yield from _score_curve(progress, context)
    elif widget == "lineage":
        yield from _lineage(progress, context)
    elif widget == "frontier":
        yield from render_gepa_ai_frontier(progress, context)
    elif widget == "craftax-map":
        yield from _craftax_map(data, context)


def render_inspect_hint(data, lines, context):
    """A spec that opts in (`inspect_hint`) says once that its selectable rows open the evidence
    inspector; nothing when no rendered row is selectable."""
    if data["spec"].get("inspect_hint", False) and any(line.key for line in lines):
        yield StyledLine(fit_cells(INSPECT_HINT, context.columns), Style.MUTED)


def render_widgets(data, context):
    widgets = data["spec"].get("widgets", {}).get(_tier(context), ())
    remaining = context.rows
    for widget in widgets:
        viewport = replace(context, rows=remaining)
        lines = tuple(islice(_widget_lines(widget, data, viewport), remaining))
        yield from lines
        remaining -= len(lines)
        if not remaining:
            return
