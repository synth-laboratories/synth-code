"""A field-selected comparison of episode measurements from one folded producer."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from fractions import Fraction

from synth_code.cells import cell_width, wrap_cells
from synth_code.fault_words import failed_line
from synth_code.limits import LIMITS
from synth_code.transcript_wrap import wrap_line
from synth_code.view import fit_cells, sanitize_text
from synth_code.views import Style, StyledLine
from synth_code.views.paired import PairedComparison
from synth_code_plugins._sdk.records import record, sequence


def _name(limit):
    return {"type": "string", "minLength": 1, "maxLength": limit}


PAIRED_COMPARISON = record(
    ("baseline", "candidate", "max_drop"),
    baseline=_name(64),
    candidate=_name(64),
    max_drop={"type": "number", "minimum": 0},
    unit=_name(32),
)


COMPARISON = record(
    ("title", "rows", "episode", "fields"),
    title=_name(96),
    rows=dict(sequence(_name(64), 4), minItems=1, description="Path segments to the episode array in the source data"),
    episode=dict(_name(64), description="Unique observation key used for inspection and reconnect"),
    subject=dict(_name(64), description="Optional human-facing subject field, which may repeat"),
    fields=dict(sequence(_name(64), 3), minItems=1, description="Numeric field names on the selected rows"),
    references=dict(sequence(_name(64), 3), description="Fields linking the displayed subject to original evidence"),
    order_by=record(("field", "direction"), field=_name(64), direction={"enum": ["ascending", "descending"]}),
    paired=PAIRED_COMPARISON,
)


def _number(value):
    if type(value) in (int, float) and abs(value) <= 1e308 and math.isfinite(value):
        return value
    return None


def _distribution(values):
    low, high = min(values), max(values)
    if low == high:
        return "constant"
    bins = [0] * 8
    # Compute bin boundaries without converting a mixed integer/float span to float.
    origin = Fraction(low)
    span = Fraction(high) - origin
    for value in values:
        index = min(len(bins) - 1, ((Fraction(value) - origin) * len(bins)) // span)
        bins[index] += 1
    levels = "·▁▂▃▄▅▆▇█"
    peak = max(bins)
    return "".join(levels[math.ceil(n * 8 / peak)] for n in bins)


_SEP = " · "
_COLUMN_SEP = " / "
_ELLIPSIS = "…"


def _fit_ellipsis(text: str, limit: int) -> str:
    """Fit sanitized text into ``limit`` display cells, marking truncation with ``…``."""
    if limit <= 0:
        return ""
    cleaned = sanitize_text(text)
    if cell_width(cleaned) <= limit:
        return cleaned
    if limit == 1:
        return _ELLIPSIS
    return fit_cells(cleaned, limit - 1) + _ELLIPSIS


def _fit_labeled_suffix(label: str, suffix: str, columns: int) -> str:
    """Preserve ``suffix`` on the right edge while ellipsizing ``label`` to fit ``columns``."""
    if columns <= 0:
        return ""
    clean_label = sanitize_text(label)
    clean_suffix = sanitize_text(suffix)
    full = f"{clean_label}{_SEP}{clean_suffix}"
    if cell_width(full) <= columns:
        return full
    label_budget = columns - cell_width(clean_suffix) - cell_width(_SEP)
    if label_budget >= 1:
        return f"{_fit_ellipsis(clean_label, label_budget)}{_SEP}{clean_suffix}"
    return fit_cells(clean_suffix, columns)


def _format_metric_summary(
    field: str, dist: str, span: str, measured: int, total: int, columns: int
) -> str:
    """Format a metric summary line while reserving cells for the full ``measured/total`` count."""
    if measured <= 0 or total < measured:
        raise ValueError(f"Invalid metric summary counts: {measured}/{total}")
    if columns <= 0:
        return ""
    clean_field = sanitize_text(field)
    clean_dist = sanitize_text(dist)
    clean_span = sanitize_text(span)
    count = f"{measured}/{total}"
    full = f"{clean_field}{_SEP}{clean_dist}{_SEP}{clean_span}{_SEP}{count} measured"
    if cell_width(full) <= columns:
        return full
    compact_tail = f"{clean_dist}{_SEP}{clean_span}{_SEP}{count}"
    compact = f"{clean_field}{_SEP}{compact_tail}"
    if cell_width(compact) <= columns:
        return compact
    min_field = max(1, min(cell_width(clean_field), LIMITS.footer_summary_min_cells))
    field_budget = columns - cell_width(compact_tail) - cell_width(_SEP)
    if field_budget >= min_field:
        return f"{_fit_ellipsis(clean_field, field_budget)}{_SEP}{compact_tail}"
    span_tail = f"{clean_span}{_SEP}{count}"
    if cell_width(span_tail) <= columns:
        return _fit_labeled_suffix(clean_field, span_tail, columns)
    return _fit_labeled_suffix(clean_field, count, columns)


def _format_columns_heading(parts: Sequence[tuple[str, str]], columns: int) -> str:
    """Fit the ``Episode · ...`` column header into ``columns`` cells while keeping sort arrows."""
    if columns <= 0:
        return ""
    prefix = "Episode · "
    cleaned = [(sanitize_text(name), sanitize_text(suffix)) for name, suffix in parts]
    full = prefix + _COLUMN_SEP.join(name + suffix for name, suffix in cleaned)
    if cell_width(full) <= columns:
        return full
    fixed = (
        cell_width(prefix)
        + cell_width(_COLUMN_SEP) * max(0, len(cleaned) - 1)
        + sum(cell_width(suffix) for _, suffix in cleaned)
    )
    budget = columns - fixed
    if not cleaned or budget < len(cleaned):
        return _fit_ellipsis(full, columns)
    widths = [cell_width(name) for name, _ in cleaned]
    for _ in range(sum(widths) - budget):
        widest = max(range(len(widths)), key=widths.__getitem__)
        widths[widest] -= 1
    rendered = (
        _fit_ellipsis(name, limit) + suffix for (name, suffix), limit in zip(cleaned, widths)
    )
    return prefix + _COLUMN_SEP.join(rendered)


def _recorded_achievements(value: object) -> frozenset[str] | None:
    if isinstance(value, (list, tuple)) and all(isinstance(name, str) and name for name in value):
        return frozenset(value)
    return None


def _paired_achievement_details(
    trials: Sequence[tuple[str, Mapping[str, object]]], selected_key: str, total: int,
) -> Iterator[tuple[str, Style]]:
    """Show selected-world membership and retention across recorded baseline worlds."""
    achievements = {
        key: (_recorded_achievements(row.get("seed_achievements")),
              _recorded_achievements(row.get("champion_achievements")))
        for key, row in trials
    }
    baseline, candidate = achievements[selected_key]
    fully_measured = 0
    eligible: Counter[str] = Counter()
    retained: Counter[str] = Counter()
    lost: Counter[str] = Counter()
    eligible_world: dict[str, str] = {}
    for world, (before, after) in achievements.items():
        if before is None:
            continue
        if after is not None:
            fully_measured += 1
        for name in before:
            eligible_world[name] = world
            eligible[name] += 1
            if after is not None:
                (retained if name in after else lost)[name] += 1

    yield f"Achievement evidence · {fully_measured}/{total} paired worlds", (
        Style.HEADING if fully_measured == total else Style.WARNING
    )
    names = set(eligible).union(baseline or (), candidate or ())
    if not names:
        unavailable = baseline is None or candidate is None
        yield ("Achievements unavailable" if unavailable else "Selected world · none earned",
               Style.WARNING if unavailable else Style.MUTED)
        return

    def membership(values: frozenset[str] | None, name: str) -> str:
        if values is None:
            return "unavailable"
        return "yes" if name in values else "no"

    # Surface losses first, then rare baseline achievements that are harder to locate by browsing.
    for name in sorted(names, key=lambda name: (not lost[name], eligible[name] or total + 1, name)):
        before = membership(baseline, name)
        after = membership(candidate, name)
        yield f"{name} · baseline {before} · candidate {after}", Style.NORMAL
        if not eligible[name]:
            continue
        unknown = eligible[name] - retained[name] - lost[name]
        measured = retained[name] + lost[name]
        summary = (f"Held-out · retained {retained[name]}/{measured} measured eligible"
                   if measured else "Held-out · retention unavailable")
        if lost[name]:
            summary += f" · lost {lost[name]}"
        if unknown:
            summary += f" · unavailable {unknown}"
        if eligible[name] == 1:
            summary += f" · {eligible_world[name]}"
        yield summary, Style.WARNING if lost[name] or unknown else Style.MUTED


def comparison_lines(board, spec, context, *, inspect=False):
    """Render only measured values. Selection resolves against the current producer row identity."""
    def line(text, style=Style.NORMAL, key=None):
        return StyledLine(fit_cells(sanitize_text(text), context.columns), style, key=key)

    rows = board
    for field in spec["rows"]:
        parent = rows
        rows = parent.get(field) if isinstance(parent, dict) else None
    if not isinstance(rows, (list, tuple)) or not rows:
        if context.rows > 1:
            yield line(spec["title"], Style.HEADING)
        yield line("Episode measurements unavailable", Style.MUTED)
        return
    identities = [row.get(spec["episode"]) if isinstance(row, dict) else None for row in rows]
    counts = Counter(key for key in identities if isinstance(key, str) and key)
    unique = [(key, row) for key, row in zip(identities, rows)
              if isinstance(key, str) and key and counts[key] == 1]
    paired = (PairedComparison(spec["paired"], unique, len(rows), parent.get("units"))
              if spec.get("paired") else None)
    if paired is not None and context.rows <= 2 and not inspect:
        summary = tuple(paired.summary())
        verdict, warning = summary[-1]
        style = Style.WARNING if warning else Style.HEADING
        if context.rows == 1:
            yield line(_fit_labeled_suffix(spec["title"], verdict, context.columns), style)
        else:
            yield line(spec["title"], Style.HEADING)
            yield line(verdict, style)
        return
    yield line(spec["title"], Style.HEADING)
    order = spec.get("order_by")
    if order:
        index = order["field"]
        direction = -1 if order["direction"] == "descending" else 1

        def rank(item):
            key, row = item
            value = _number(row.get(index))
            return (value is None, direction * value if value is not None else 0, key)

        unique.sort(key=rank)

    def row_title(key, row):
        subject = row.get(spec.get("subject"))
        if isinstance(subject, str) and subject.strip() and subject != key:
            return f"{subject} · {key}"
        return key

    def episode_lines(items):
        for key, row in items:
            values = [_number(row.get(field)) for field in spec["fields"]]
            title = row_title(key, row)
            breach = False
            if paired is not None:
                change, breach = paired.change(key)
                title += " · " + change
            text = title + " · " + " / ".join("unmeasured" if v is None else f"{v:g}" for v in values)
            # If the row key is itself a receipt, retain its related identities in the overview.
            references = spec.get("references", ())
            if spec["episode"] in references:
                for field in references:
                    if field not in (spec["episode"], spec.get("subject")) and isinstance(row.get(field), str) and row[field]:
                        text += f" · {field} {row[field]}"
            yield line(text, Style.WARNING if breach or None in values else Style.NORMAL, key=key)

    if inspect:
        selected = next(((key, row) for key, row in unique if key == context.selected_key), None)
        if selected is None:
            yield line("Selected episode unavailable", Style.WARNING)
            return
        key, row = selected
        for part in wrap_cells(sanitize_text(f"Episode · {key}"), context.columns):
            yield line(part, Style.HEADING)
        if spec.get("subject"):
            subject = row.get(spec["subject"])
            for part in wrap_cells(sanitize_text(f"{spec['subject']} · {subject if isinstance(subject, str) and subject.strip() else 'unavailable'}"), context.columns):
                yield line(part)
        if paired is not None:
            change, breach = paired.change(key)
            yield line(change, Style.WARNING if breach else Style.NORMAL)
        for field in spec["fields"]:
            value = _number(row.get(field))
            yield line(f"{field} · {value if value is not None else 'unmeasured'}")
        for field in spec.get("references", ()):
            ref = row.get(field)
            detail = f"{field} · {ref if isinstance(ref, str) and ref else 'unavailable'}"
            for part in wrap_cells(sanitize_text(detail), context.columns):
                yield line(part, Style.MUTED)
        if tuple(spec["rows"]) == ("hillclimb", "paired_worlds") and spec["episode"] == "world":
            held_out = parent.get("held_out")
            reported_pairs = held_out.get("pairs") if isinstance(held_out, dict) else None
            total = max(len(rows), reported_pairs) if type(reported_pairs) is int else len(rows)
            for text, style in _paired_achievement_details(unique, key, total):
                for part in wrap_line(sanitize_text(text), context.columns):
                    yield line(part, style)
        if len(unique) > 1:
            index = next(i for i, (episode, _) in enumerate(unique) if episode == key)
            yield line(_format_columns_heading([(field, "") for field in spec["fields"]], context.columns), Style.HEADING)
            yield from episode_lines(unique[max(0, index - 1):index + 2])
        return
    if len(unique) != len(rows):
        yield line(
            _fit_labeled_suffix("Ambiguous or missing episode ID", f"{len(rows) - len(unique)}/{len(rows)}", context.columns),
            Style.WARNING,
        )
    if paired is not None:
        for text, warning in paired.summary():
            yield line(text, Style.WARNING if warning else Style.HEADING)
    # A named metric list can mix counts, ratios and durations. There is no
    # common distribution for that column. Keep its labels next to the values.
    if (spec["rows"] == ["metrics"] and spec["episode"] == "name" and spec["fields"] == ["value"]
            and not paired and not spec.get("references") and not spec.get("subject")):
        for key, row in unique:
            value = _number(row.get("value"))
            number = "unmeasured" if value is None else f"{value:g}"
            yield line(_fit_labeled_suffix(key, number, context.columns),
                       Style.WARNING if value is None else Style.NORMAL, key=key)
        return
    for field in spec["fields"]:
        values = [v for _, row in unique if (v := _number(row.get(field))) is not None]
        if values:
            span = f"{min(values):g}…{max(values):g}"
            yield line(_format_metric_summary(field, _distribution(values), span, len(values), len(rows), context.columns))
        else:
            yield line(_fit_labeled_suffix(field, "unmeasured", context.columns), Style.WARNING)
    heading_parts = [
        (field, (" ↓" if order["direction"] == "descending" else " ↑") if order and field == order["field"] else "")
        for field in spec["fields"]
    ]
    yield line(_format_columns_heading(heading_parts, context.columns), Style.HEADING)
    yield from episode_lines(unique)
    for key, row in unique:
        if key == context.selected_key:
            yield line(f"Selected {spec['episode']} · {key}", Style.HEADING)
            for field in spec["fields"]:
                value = _number(row.get(field))
                yield line(f"{field} · {value if value is not None else 'unmeasured'}")
            # A receipt used as the row identity is already visible in this heading.
            for field in spec.get("references", ()):
                if field != spec["episode"]:
                    ref = row.get(field)
                    value = ref if isinstance(ref, str) and ref.strip() else "unavailable"
                    yield line(f"{field.replace('_', ' ')} · {value}", Style.MUTED)
            break


_CLASSIFICATION_LABELS = {
    "confirmed_gain": ("Confirmed gain", Style.HEADING),
    "gain_reversed": ("Gain reversed", Style.WARNING),
    "non_reproduced": ("Non-reproduced", Style.WARNING),
    "incomparable": ("Incomparable", Style.WARNING),
    "insufficient_evidence": ("Insufficient evidence", Style.MUTED),
}

_MODE_LABELS = {
    "checkpoint_continuation": "Checkpoint continuation",
    "matched_seed_rerun": "Matched-seed rerun",
    "ablation_rerun": "Ablation rerun",
}


def _fmt_signed_metric(value, unit: str) -> str:
    num = _number(value)
    if num is None:
        return "unavailable"
    sign = "+" if num > 0 else "−" if num < 0 else ""
    suffix = f" {unit}" if unit else ""
    return f"{sign}{abs(num):g}{suffix}"


def _fmt_measurement_cell(cell, unit: str) -> str:
    if not isinstance(cell, dict) or cell.get("state") != "measured":
        reason = cell.get("reason") if isinstance(cell, dict) else None
        return failed_line("unavailable", reason if isinstance(reason, str) else "")
    num = _number(cell.get("value"))
    if num is None:
        return "unavailable"
    suffix = f" {unit}" if unit else ""
    return f"{num:g}{suffix}"


def render_bounded_comparison_lines(payload, columns: int):
    """Render concise, label-only lines keeping hypotheses, predictions, and outcomes distinct."""
    def line(text: str, style: Style = Style.NORMAL, key: str | None = None) -> StyledLine:
        return StyledLine(fit_cells(sanitize_text(text), columns), style, key=key)

    yield line(str(payload.get("title") or "Bounded comparison"), Style.HEADING)
    cls_key = str(payload.get("classification") or "insufficient_evidence")
    badge, badge_style = _CLASSIFICATION_LABELS.get(cls_key, ("Unknown", Style.WARNING))
    reason = payload.get("reason")
    yield line(failed_line(badge, reason if isinstance(reason, str) else ""), badge_style)
    mode_key = str(payload.get("execution_mode") or "")
    mode_label = _MODE_LABELS.get(mode_key, mode_key or "unavailable")
    yield line(f"Mode · {mode_label}", Style.MUTED)
    metric = str(payload.get("metric") or "metric")
    d_unit = str(payload.get("discovery_unit") or "")
    c_unit = str(payload.get("confirmation_unit") or "")
    d_pairs = payload.get("discovery_pairs")
    c_pairs = payload.get("confirmation_pairs")
    d_cov = f" · {d_pairs[0]}/{d_pairs[1]}" if isinstance(d_pairs, (list, tuple)) and len(d_pairs) == 2 else ""
    c_cov = f" · {c_pairs[0]}/{c_pairs[1]}" if isinstance(c_pairs, (list, tuple)) and len(c_pairs) == 2 else ""
    yield line("Outcomes", Style.HEADING)
    yield line(f"Discovery {metric} · Δ {_fmt_signed_metric(payload.get('discovery_delta'), d_unit)}{d_cov}")
    yield line(f"Holdout {metric} · Δ {_fmt_signed_metric(payload.get('confirmation_delta'), c_unit)}{c_cov}")
    hypotheses = payload.get("hypotheses") or ()
    if hypotheses:
        winners = set(payload.get("winning_hypothesis_ids") or ())
        refuted = set(payload.get("refuted_hypothesis_ids") or ())
        yield line("Hypotheses & predictions", Style.HEADING)
        for item in hypotheses:
            hid = str(item.get("id") or "")
            role = "leading" if item.get("is_leading") else "rival"
            verdict = "matched" if hid in winners else "refuted" if hid in refuted else "ungraded"
            pred = f"{item.get('direction')} ≥ {item.get('min_delta')} {item.get('unit') or ''}".strip()
            yield line(f"{hid} · {role} · {verdict} · {pred}", Style.NORMAL, key=hid or None)
    if payload.get("preserve_negative_result"):
        yield line("Negative result · preserved", Style.WARNING)
    decision = payload.get("decision")
    if isinstance(decision, str) and decision:
        yield line(f"Decision · {decision}", Style.MUTED)


def render_cross_source_lines(payload, columns: int):
    """Render cross-source join-key comparison with source revisions, denominators, and missing states."""
    def line(text: str, style: Style = Style.NORMAL, key: str | None = None) -> StyledLine:
        return StyledLine(fit_cells(sanitize_text(text), columns), style, key=key)

    left = payload.get("left") or {}
    right = payload.get("right") or {}
    short = LIMITS.approval_hash_chars_shown
    l_rev = str(left.get("revision_sha256") or "")[:short]
    r_rev = str(right.get("revision_sha256") or "")[:short]
    yield line(f"{left.get('metric', 'left')} vs {right.get('metric', 'right')}", Style.HEADING)
    jk = payload.get("join_key") or {}
    yield line(" × ".join(("Join key · " + str(jk.get("entity_field") or "none"), str(jk.get("replicate_field") or "none"))), Style.MUTED)
    yield line(f"Revisions · {left.get('source_id', 'left')}@{l_rev} · {right.get('source_id', 'right')}@{r_rev}", Style.MUTED)
    if payload.get("comparability") != "comparable":
        yield line(f"Incomparable · {payload.get('incomparable_reason') or 'incompatible sources'}", Style.WARNING)
        return
    den = payload.get("denominators") or {}
    inc, tot = den.get("included", 0), den.get("total", 0)
    left_out, unav = den.get("excluded", 0), den.get("unavailable", 0)
    yield line(f"Coverage · {inc}/{tot} included · {left_out} excluded · {unav} unavailable", Style.WARNING if inc != tot else Style.NORMAL)
    l_unit = str(left.get("unit") or "")
    r_unit = str(right.get("unit") or "")
    for row in payload.get("rows") or ():
        key = str(row.get("key") or "")
        role = str(row.get("role") or "")
        l_txt = _fmt_measurement_cell(row.get("left"), l_unit)
        r_txt = _fmt_measurement_cell(row.get("right"), r_unit)
        delta = row.get("delta")
        tail = f" · Δ {_fmt_signed_metric(delta, l_unit)}" if delta is not None else ""
        style = Style.WARNING if row.get("status") != "included" or role in {"loss", "counterexample"} else Style.NORMAL
        yield line(f"{key} · {role} · {l_txt} / {r_txt}{tail}", style, key=key or None)
