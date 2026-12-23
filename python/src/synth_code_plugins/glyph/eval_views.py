"""Width-aware multi-episode evaluation scoreboard and trajectory evidence views."""

from __future__ import annotations

import math
import time
from collections.abc import Iterator, Mapping
from typing import Any

from synth_code.cells import cell_width, wrap_cells
from synth_code.labels import code_words, said_words
from synth_code.view import fit_cells
from synth_code.views import Pill, Style, StyledLine
from synth_code.views.model import CellLine
from synth_code.views.primitives import render_content, tier_width

__all__ = [
    "render_eval_spec",
    "render_eval_widget",
]

_SPARK_CHARS = "▁▂▃▄▅▆▇█"
_STATUS_GLYPH = {
    "completed": "✓",
    "running": "●",
    "waiting": "◐",
    "queued": "○",
    "error": "✕",
    "cancelled": "⊘",
    "in_doubt": "!",
    "lost": "!",
}
_BUDGET_STOP_REASONS = frozenset({
    "call_budget_exhausted",
    "time_budget_exhausted",
    "usd_budget_exhausted",
    "input_token_budget_exhausted",
})
_HORIZON_STOP_REASONS = frozenset({"max_steps", "engine_truncated"})
_TILE_STYLES = {
    ".": Style.MUTED,
    "_": Style.MUTED,
    ",": Style.MUTED,
    ";": Style.MUTED,
    "T": Style.ADDED,
    "Y": Style.ADDED,
    "y": Style.ADDED,
    "p": Style.ADDED,
    "R": Style.ADDED,
    "P": Style.SELECTED,
    "Z": Style.ERROR,
    "S": Style.ERROR,
    "B": Style.ERROR,
    "A": Style.ERROR,
    "W": Style.ERROR,
    "~": Style.WARNING,
    "L": Style.WARNING,
    "u": Style.WARNING,
    "d": Style.HEADING,
    "s": Style.HEADING,
    "r": Style.HEADING,
    ">": Style.HEADING,
    "<": Style.HEADING,
    "a": Style.HEADING,
    "F": Style.HEADING,
}


def _lane_glyph(lane: Mapping[str, Any]) -> str:
    """Single-cell glyph distinguishing death, budget exhaustion, horizon caps, and clean victory."""
    status = lane["status"]
    if status == "completed":
        if lane.get("reward_state") == "unavailable":
            return "◌"
        stop = lane.get("stop_reason") or ""
        if stop == "death":
            return "†"
        if stop in _BUDGET_STOP_REASONS or stop.endswith("_budget_exhausted"):
            return "◷"
        if stop in _HORIZON_STOP_REASONS:
            return "■"
        return "✓"
    return _STATUS_GLYPH.get(status, "?")


def _clip_ellipsis(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if cell_width(text) <= width:
        return text
    if width == 1:
        return "…"
    return fit_cells(text, width - 1).rstrip() + "…"


def _pad(text: str, width: int, *, right: bool = False) -> str:
    clipped = _clip_ellipsis(text, width)
    gap = max(0, width - cell_width(clipped))
    return (" " * gap + clipped) if right else (clipped + " " * gap)


def _wrap_line(line: StyledLine, columns: int) -> Iterator[StyledLine]:
    if columns <= 0 or fit_cells(line.text, columns) == line.text:
        yield line
        return
    for index, part in enumerate(wrap_cells(line.text, columns)):
        yield StyledLine(part, line.style, line.key if index == 0 else None)


def _fmt_reward(value: float | None, state: str, *, width: int | None = 6) -> str:
    if state == "unavailable" or value is None:
        formatted = "—"
    else:
        formatted = f"{value:.2f}" if abs(value) < 100 else f"{value:.1f}"
        if state == "provisional":
            formatted = f"~{formatted}"
    if width is None:
        return formatted
    return _pad(formatted, width, right=True)


def _fmt_num(value: float | None) -> str:
    if value is None or not math.isfinite(value):
        return "—"
    return f"{value:.2f}" if abs(value) < 100 else f"{value:.1f}"


def _fmt_tokens(count: int | None) -> str:
    if count is None:
        return "—"
    if count >= 1_000_000:
        return f"{count / 1_000_000:.2f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}k"
    return str(count)


def _fmt_usd(amount: float | None, basis: str | None) -> str:
    if amount is None:
        return "spend unavailable"
    label = f"${amount:.4f}" if 0 < amount < 0.01 else f"${amount:.2f}"
    if basis == "free_beta_estimate":
        return f"Est {label} (free beta)"
    if basis == "zero_scripted":
        return "Est $0.00 (scripted)"
    if basis == "confirmed":
        return f"Spent {label}"
    return f"Est {label}"


def _fmt_age(last_event_ms: int | None, *, now_ms: int | None = None) -> str:
    if last_event_ms is None:
        return "—"
    ref = int(time.time() * 1000) if now_ms is None else now_ms
    delta_s = max(0, (ref - last_event_ms) // 1000)
    if delta_s >= 3600:
        return f"{delta_s // 3600}h"
    if delta_s >= 60:
        return f"{delta_s // 60}m"
    return f"{delta_s}s"


def _progress_bar(step: int, max_steps: int | None, width: int) -> str:
    if width <= 0:
        return ""
    if not max_steps or max_steps <= 0 or step <= 0:
        return "░" * width
    if step >= max_steps:
        return "█" * width
    filled = max(1, min(width - 1, (step * width) // max_steps))
    return "█" * filled + "░" * (width - filled)


def _sparkline(values: list[float | None], scale_low: float, scale_high: float, width: int) -> str:
    clean = [v for v in values if v is not None and math.isfinite(v)]
    if not clean or width <= 0:
        return "·" * min(4, max(1, width))
    if len(clean) > width:
        if width == 1:
            clean = [clean[-1]]
        else:
            clean = [clean[i * (len(clean) - 1) // (width - 1)] for i in range(width)]
    span = scale_high - scale_low
    chars = []
    for val in clean:
        if span <= 1e-12:
            bucket = 0 if val <= 0 else len(_SPARK_CHARS) // 2
        else:
            frac = max(0.0, min(1.0, (val - scale_low) / span))
            bucket = min(len(_SPARK_CHARS) - 1, int(frac * (len(_SPARK_CHARS) - 1) + 1e-9))
        chars.append(_SPARK_CHARS[bucket])
    return "".join(chars)


def _cohort_scale(eval_data: Mapping[str, Any]) -> tuple[float, float]:
    values: list[float] = [0.0]
    for lane in eval_data.get("lanes") or ():
        if lane.get("reward") is not None:
            values.append(float(lane["reward"]))
        for pt in lane.get("reward_history") or ():
            if pt is not None:
                values.append(float(pt))
    low = min(values)
    high = max(values)
    if high <= low:
        high = low + 1.0
    return low, high


def _lane_style(lane: Mapping[str, Any], *, selected: bool) -> Style:
    if selected:
        return Style.SELECTED
    status = lane["status"]
    if status in {"error", "lost", "in_doubt"}:
        return Style.ERROR
    if status in {"waiting", "cancelled"}:
        return Style.WARNING
    if lane["reward_state"] == "unavailable" and status == "completed":
        return Style.WARNING
    if status == "completed":
        reward = lane.get("reward")
        return Style.ADDED if (reward is not None and reward > 0) else Style.NORMAL
    if status == "queued":
        return Style.MUTED
    return Style.NORMAL


def _lane_state_text(lane: Mapping[str, Any], *, compact: bool = False) -> str:
    status = lane["status"]
    glyph = _lane_glyph(lane)
    if status == "completed" and lane["reward_state"] == "unavailable":
        reason = lane.get("unavailable_reason") or "unmeasured"
        return f"{glyph} {said_words(reason)}"
    if status in {"error", "lost", "in_doubt", "cancelled"}:
        reason = lane.get("stop_reason") or lane.get("unavailable_reason") or status
        return f"{glyph} {said_words(reason)}"
    if status == "waiting":
        wait = lane.get("waiting_on") or "waiting"
        return f"{glyph} {wait}"
    if status == "queued":
        return f"{glyph} queued"
    if status == "running":
        latest = lane.get("latest_unlock") or lane.get("action") or "running"
        return f"{glyph} {latest}"
    stop = lane.get("stop_reason") or "completed"
    if compact:
        return f"{glyph} {stop}"
    latest = lane.get("latest_unlock")
    return f"{glyph} {stop} · {latest}" if latest else f"{glyph} {stop}"


def _select_lane(eval_data: Mapping[str, Any], selected_key: str | None) -> dict[str, Any] | None:
    lanes = eval_data.get("lanes") or ()
    if not lanes:
        return None
    if selected_key:
        for lane in lanes:
            if selected_key in {lane["id"], lane.get("attempt_id"), lane.get("request_id")}:
                return lane
    leading = eval_data.get("leading_settled_lane")
    if leading:
        for lane in lanes:
            if lane["id"] == leading:
                return lane
    for lane in lanes:
        if lane["status"] in {"running", "waiting"}:
            return lane
    return lanes[0]


def _lookup_lane_map(data: Mapping[str, Any], lane: Mapping[str, Any]) -> dict[str, Any] | None:
    trial_maps = data.get("trial_maps")
    if isinstance(trial_maps, Mapping):
        for key in (lane["id"], lane.get("attempt_id")):
            if key and key in trial_maps and isinstance(trial_maps[key], Mapping):
                return dict(trial_maps[key])
    return None


def _short_seed(lane: Mapping[str, Any]) -> str:
    return f"s{int(lane['seed']):02d}"


def _short_sha(digest_str: str | None) -> str:
    if not digest_str:
        return "—"
    return digest_str[:8]


def _header_lines(data: Mapping[str, Any], eval_data: Mapping[str, Any], columns: int) -> list[StyledLine]:
    spec = data["spec"]
    counts = eval_data["counts"]
    phase = eval_data["phase"].upper()
    icon = spec.get("icon", "◈")
    model = eval_data.get("model_returned") or eval_data.get("model") or spec.get("name", "Eval")
    raw_target = eval_data.get("target")
    suite = (
        "Craftax Full"
        if raw_target == "craftax-full"
        else raw_target or spec.get("name", "Eval")
    )
    effort = eval_data.get("effort")
    effort_tag = f" ({effort})" if effort and effort != "none" else ""
    world_tag = f" · {eval_data['world_levels']}L" if eval_data.get("world_levels") else ""
    horizon_parts = []
    if eval_data.get("max_steps"):
        horizon_parts.append(f"{eval_data['max_steps']}st")
    if eval_data.get("max_calls"):
        horizon_parts.append(f"{eval_data['max_calls']}c")
    horizon_tag = f" · {'/'.join(horizon_parts)}" if horizon_parts else ""
    title_base = f"{icon} {suite} · {model}{effort_tag}"
    if columns >= 80:
        title_base += f"{horizon_tag}{world_tag}"
    phase_style = (
        Style.ADDED
        if phase == "SETTLED" and counts["failed"] == 0 and counts["unmeasured"] == 0
        else Style.WARNING
        if phase in {"WAITING", "INCOMPLETE"} or counts["unmeasured"] > 0
        else Style.ERROR
        if counts["failed"] > 0 and phase == "SETTLED"
        else Style.HEADING
    )

    lines: list[StyledLine] = []
    badge = f" {code_words(phase)}"
    title_budget = max(8, columns - cell_width(badge) - 2)
    title_fitted = fit_cells(title_base, title_budget)
    gap = max(1, columns - cell_width(title_fitted) - cell_width(badge))
    lines.append(
        CellLine.compose(
            StyledLine(title_fitted, Style.HEADING),
            StyledLine(" " * gap, Style.NORMAL),
            StyledLine(badge, phase_style),
        )
    )

    lead_verb = "Settled" if phase == "SETTLED" else "Ended"
    settled_part = f"{lead_verb} {counts['ended']}/{counts['planned']} · Judged {counts['judged']}"
    if counts["running"] or counts["waiting"]:
        active_part = f" · Run {counts['running']}"
        if counts["waiting"]:
            active_part += f" · Wait {counts['waiting']}"
        settled_part += active_part
    elif counts["unmeasured"]:
        settled_part += f" · Unmeas {counts['unmeasured']}"
    if counts["failed"]:
        settled_part += f" · Fail {counts['failed']}"

    mean_val = eval_data.get("cohort_mean_reward")
    if mean_val is not None:
        lo = _fmt_num(eval_data.get("cohort_min_reward"))
        hi = _fmt_num(eval_data.get("cohort_max_reward"))
        score_part = f"Judged mean {_fmt_num(mean_val)} ({lo}…{hi})"
    else:
        score_part = "Judged mean —"
    prov = eval_data.get("provisional_mean_reward")
    if prov is not None and (counts["running"] or counts["waiting"]):
        score_part += f" · Prov ~{_fmt_num(prov)}"

    if columns >= 96:
        bar_w = min(14, max(0, columns - cell_width(settled_part) - cell_width(score_part) - 7))
        bar = _progress_bar(counts["ended"], counts["planned"], bar_w)
        bar_chunk = f"  {bar}" if bar else ""
        combined = f"{settled_part}{bar_chunk}  │  {score_part}"
        if cell_width(combined) <= columns:
            lines.append(
                CellLine.compose(
                    StyledLine(settled_part, Style.NORMAL),
                    StyledLine(bar_chunk, Style.HEADING),
                    StyledLine("  │  ", Style.MUTED),
                    StyledLine(score_part, Style.ADDED if mean_val is not None else Style.MUTED),
                )
            )
            return lines
    if columns >= 80:
        combined = f"{settled_part} · {score_part}"
        if cell_width(combined) <= columns:
            lines.append(StyledLine(combined, Style.NORMAL))
            return lines
    bar_w = min(12, max(0, columns - cell_width(settled_part) - 3))
    if bar_w >= 6 and counts["planned"]:
        bar = _progress_bar(counts["ended"], counts["planned"], bar_w)
        lines.append(
            CellLine.compose(
                StyledLine(settled_part, Style.NORMAL),
                StyledLine("  " + bar, Style.HEADING),
            )
        )
    else:
        lines.append(StyledLine(_clip_ellipsis(settled_part, columns), Style.NORMAL))
    lines.append(StyledLine(_clip_ellipsis(score_part, columns), Style.ADDED if mean_val is not None else Style.MUTED))
    return lines


def _footer_lines(eval_data: Mapping[str, Any], columns: int) -> list[StyledLine]:
    lines: list[StyledLine] = []
    p_tok = eval_data.get("total_prompt_tokens")
    c_tok = eval_data.get("total_completion_tokens")
    cached = eval_data.get("total_cached_tokens")
    calls = eval_data.get("total_calls")
    max_calls = eval_data.get("max_calls")
    planned = eval_data["counts"]["planned"]
    usd_text = _fmt_usd(eval_data.get("total_estimated_usd"), eval_data.get("cost_basis"))

    if columns < 74:
        compact_parts = []
        if calls is not None:
            cap = f"/{max_calls * planned}" if max_calls and planned else ""
            compact_parts.append(f"{calls}{cap} calls")
        if p_tok is not None and c_tok is not None:
            compact_parts.append(f"{_fmt_tokens(p_tok + c_tok)} tok")
        elif p_tok is not None or c_tok is not None:
            compact_parts.append(f"{_fmt_tokens(p_tok)}/{_fmt_tokens(c_tok)} tok")
        short_usd = usd_text.replace(" (free beta)", "").replace(" (scripted)", "")
        compact_parts.append(short_usd)
        lines.append(StyledLine(_clip_ellipsis(" · ".join(compact_parts), columns), Style.MUTED))
    else:
        parts = []
        if p_tok is not None or c_tok is not None:
            tok_str = f"Tok {_fmt_tokens(p_tok)}/{_fmt_tokens(c_tok)}"
            if cached is not None and p_tok:
                pct = min(100, round(100.0 * cached / max(1, p_tok)))
                tok_str += f" ({pct}% cache)"
            parts.append(tok_str)
        if calls is not None:
            cap = f"/{max_calls * planned}" if max_calls and planned else ""
            parts.append(f"Calls {calls}{cap}")
        parts.append(usd_text)
        if columns >= 104:
            parts.append("ach = unique unlocks/ep")
        lines.append(StyledLine(_clip_ellipsis(" · ".join(parts), columns), Style.MUTED))

    if eval_data["phase"] in {"settled", "incomplete"}:
        stops = eval_data.get("stop_reasons") or ()
        top_ach = eval_data.get("achievement_totals") or ()
        report_parts = []
        if stops:
            max_stops = 2 if columns < 74 else 3 if columns < 100 else 4
            stop_str = ", ".join(f"{item['name']} {item['count']}" for item in stops[:max_stops])
            report_parts.append(f"Stops: {stop_str}")
        if top_ach and columns >= 74:
            max_ach = 2 if columns < 104 else 3
            ach_str = ", ".join(
                f"{item['name']} {item['count']}/{planned}" for item in top_ach[:max_ach]
            )
            report_parts.append(f"Top ach: {ach_str}")
        if report_parts:
            lines.append(StyledLine(_clip_ellipsis(" · ".join(report_parts), columns), Style.MUTED))
    return lines


def _format_lane_row_48(lane: Mapping[str, Any], *, selected: bool, leading: bool, columns: int) -> StyledLine:
    marker = "▸" if selected else ("★" if leading else " ")
    seed_col = _short_seed(lane)
    step_str = f"{lane['step']}/{lane['max_steps']}" if lane.get("max_steps") else str(lane["step"])
    rew_str = _fmt_reward(lane.get("reward"), lane["reward_state"], width=6)
    ach_str = f"{lane['achievement_count']:>2}a"
    state_str = _lane_state_text(lane, compact=True)
    prefix = f"{marker}{seed_col} {_pad(step_str, 7, right=True)} {rew_str} {ach_str} "
    rem = max(4, columns - cell_width(prefix))
    text = prefix + _clip_ellipsis(state_str, rem)
    return StyledLine(_clip_ellipsis(text, columns), _lane_style(lane, selected=selected), lane["id"])


def _format_lane_row_80(
    lane: Mapping[str, Any],
    *,
    selected: bool,
    leading: bool,
    columns: int,
    now_ms: int | None,
) -> StyledLine:
    marker = "▸" if selected else ("★" if leading else " ")
    seed_col = _short_seed(lane)
    step_str = f"{lane['step']}/{lane['max_steps']}" if lane.get("max_steps") else str(lane["step"])
    prog = _progress_bar(lane["step"], lane.get("max_steps"), 6)
    rew_str = _fmt_reward(lane.get("reward"), lane["reward_state"], width=6)
    ach_str = f"{lane['achievement_count']:>3}"
    age_str = _pad(_fmt_age(lane.get("last_event_ms"), now_ms=now_ms), 4, right=True)
    left = f"{marker}{seed_col}  {_pad(step_str, 7, right=True)}  {prog}  {rew_str}  {ach_str}  "
    state_budget = max(8, columns - cell_width(left) - cell_width(age_str) - 1)
    state_col = _pad(_lane_state_text(lane, compact=False), state_budget)
    text = f"{left}{state_col} {age_str}"
    return StyledLine(fit_cells(text, columns), _lane_style(lane, selected=selected), lane["id"])


def _format_lane_row_wide(
    lane: Mapping[str, Any],
    *,
    selected: bool,
    leading: bool,
    width: int,
) -> StyledLine:
    marker = "▸" if selected else ("★" if leading else " ")
    seed_col = _short_seed(lane)
    step_str = f"{lane['step']}/{lane['max_steps']}" if lane.get("max_steps") else str(lane["step"])
    prog = _progress_bar(lane["step"], lane.get("max_steps"), 6)
    rew_str = _fmt_reward(lane.get("reward"), lane["reward_state"], width=6)
    ach_str = f"{lane['achievement_count']:>3}"
    prefix = f"{marker}{seed_col} {_pad(step_str, 7, right=True)} {prog} {rew_str} {ach_str} "
    state_budget = max(6, width - cell_width(prefix))
    state_col = _pad(_lane_state_text(lane, compact=True), state_budget)
    text = _pad(prefix + state_col, width)
    return StyledLine(text, _lane_style(lane, selected=selected), lane["id"])


def _compact_inspector_lines(
    lane: Mapping[str, Any],
    scale: tuple[float, float],
    columns: int,
    *,
    show_chronology: bool,
) -> list[StyledLine]:
    lines: list[StyledLine] = []
    seed_label = _short_seed(lane)
    rew_str = _fmt_reward(lane.get("reward"), lane["reward_state"], width=None)
    state_tag = lane["reward_state"]
    if state_tag == "unavailable" and lane.get("unavailable_reason"):
        state_tag = f"unmeasured: {lane['unavailable_reason']}"
    delta = lane.get("reward_delta")
    delta_part = ""
    if delta is not None and abs(delta) > 1e-9:
        delta_part = f" (Δ {delta:+.2f})"
    spark = _sparkline(lane.get("reward_history") or [], scale[0], scale[1], 10)
    lead = f"Selected {seed_label} · {_lane_state_text(lane, compact=True)} · Rew {rew_str} [{state_tag}]{delta_part}"
    if show_chronology:
        lead += f" · {spark}"
    lines.append(StyledLine(_clip_ellipsis(lead, columns), Style.HEADING))

    if show_chronology:
        unlocks = lane.get("unlock_history") or ()
        if unlocks:
            chain = " → ".join(f"#{u['step']} {u['name']}" for u in unlocks[-3:])
            prefix = f"Unlocks ({lane['achievement_count']}): "
            if len(unlocks) > 3:
                prefix += "… → "
            lines.append(StyledLine(_clip_ellipsis(prefix + chain, columns), Style.ADDED))
        else:
            lines.append(StyledLine(_clip_ellipsis(f"Unlocks ({lane['achievement_count']}): none recorded", columns), Style.MUTED))
        refs = []
        if lane.get("frame_rel"):
            refs.append(lane["frame_rel"].split("/", 2)[-1])
        if lane.get("checkpoint_rel"):
            cp = lane["checkpoint_rel"].split("/", 2)[-1]
            if lane.get("checkpoint_sha256"):
                cp += f" ({_short_sha(lane['checkpoint_sha256'])})"
            refs.append(cp)
        if lane.get("error_summary"):
            refs.append(f"err: {lane['error_summary']}")
        if refs:
            lines.append(StyledLine(_clip_ellipsis("Receipt: " + " · ".join(refs), columns), Style.MUTED))
    else:
        latest = lane.get("latest_unlock") or lane.get("stop_reason") or lane["status"]
        detail = f"{seed_label} · {lane['achievement_count']} ach · {latest} · {spark}"
        lines.append(StyledLine(_clip_ellipsis(detail, columns), Style.MUTED))
    return lines


def _wide_inspector_lines(
    data: Mapping[str, Any],
    lane: Mapping[str, Any],
    scale: tuple[float, float],
    width: int,
) -> list[StyledLine]:
    """Build the right-hand trajectory inspector column for 96+ column layouts."""
    lines: list[StyledLine] = []
    seed_label = _short_seed(lane)
    lvl = f" · L{lane['level']}" if lane.get("level") is not None else ""
    title = f"Trajectory · {seed_label} · step {lane['step']}{lvl}"
    lines.append(StyledLine(_pad(title, width), Style.HEADING))

    frame_map = _lookup_lane_map(data, lane)
    rows = frame_map.get("rows") if frame_map else None
    has_map = (
        isinstance(rows, list)
        and len(rows) == 9
        and all(isinstance(r, str) and len(r) == 9 for r in rows)
        and width >= 21
    )
    if has_map:
        wide_tiles = width >= 29
        inner_w = 27 if wide_tiles else 19
        border_top = "┌" + "─" * inner_w + "┐"
        border_bot = "└" + "─" * inner_w + "┘"
        lines.append(StyledLine(_pad(border_top, width), Style.MUTED))
        for r in rows:
            spans: list[StyledLine] = [StyledLine("│", Style.MUTED)]
            if wide_tiles:
                for ch in r:
                    spans.append(StyledLine(f" {ch} ", _TILE_STYLES.get(ch, Style.NORMAL)))
            else:
                spans.append(StyledLine(" ", Style.NORMAL))
                for ch in r:
                    spans.append(StyledLine(ch + " ", _TILE_STYLES.get(ch, Style.NORMAL)))
            spans.append(StyledLine("│", Style.MUTED))
            used = 2 + inner_w
            if width > used:
                spans.append(StyledLine(" " * (width - used), Style.NORMAL))
            lines.append(CellLine.compose(*spans))
        lines.append(StyledLine(_pad(border_bot, width), Style.MUTED))
    else:
        lines.append(StyledLine(_pad("Craftax map unavailable (no frame)", width), Style.MUTED))

    rew_val = lane.get("reward")
    rew_str = _fmt_reward(rew_val, lane["reward_state"], width=None)
    state_tag = lane["reward_state"]
    if state_tag == "unavailable" and lane.get("unavailable_reason"):
        state_tag = lane["unavailable_reason"]
    delta = lane.get("reward_delta")
    delta_txt = f" Δ{delta:+.1f}" if (delta is not None and abs(delta) > 1e-9) else ""
    spark = _sparkline(lane.get("reward_history") or [], scale[0], scale[1], min(8, max(4, width - 25)))
    rew_style = (
        Style.WARNING
        if lane["reward_state"] != "measured"
        else Style.ADDED
        if (rew_val is not None and rew_val > 0)
        else Style.NORMAL
    )
    lines.append(StyledLine(_pad(f"Rew {rew_str} [{state_tag}]{delta_txt} {spark}", width), rew_style))
    act = lane.get("action") or "—"
    stop = lane.get("stop_reason") or lane["status"]
    lines.append(StyledLine(_pad(f"Act {act} · Stop {stop}", width), Style.NORMAL))

    unlocks = lane.get("unlock_history") or ()
    if unlocks:
        latest = unlocks[-1]
        lines.append(
            StyledLine(_pad(f"Ach ({lane['achievement_count']}): step {latest['step']} {latest['name']}", width), Style.ADDED)
        )
    else:
        lines.append(StyledLine(_pad(f"Ach ({lane['achievement_count']}): none", width), Style.MUTED))

    if lane.get("frame_rel"):
        short_frame = lane["frame_rel"].split("/", 2)[-1]
        lines.append(StyledLine(_pad(f"Head {short_frame}", width), Style.MUTED))
    if lane.get("checkpoint_rel"):
        short_cp = lane["checkpoint_rel"].split("/")[-1]
        lines.append(StyledLine(_pad(f"Ckpt {short_cp} · {_short_sha(lane.get('checkpoint_sha256'))}", width), Style.MUTED))
    elif lane.get("error_summary"):
        lines.append(StyledLine(_pad(f"Error: {lane['error_summary']}", width), Style.ERROR))
    return lines


def render_eval_spec(data: dict[str, Any], context, *, compact: bool) -> Iterator[StyledLine]:
    """Render the multi-episode evaluation scoreboard at 48, 80, and 96+ columns."""
    eval_data = data.get("eval")
    if not isinstance(eval_data, dict):
        yield StyledLine("Evaluation projection unavailable", Style.MUTED)
        return
    spec = data["spec"]
    counts = eval_data["counts"]
    title = f"{spec['icon']} {spec['name']}"

    if compact:
        mean_str = _fmt_num(eval_data.get("cohort_mean_reward"))
        summary = f"{title} · {counts['ended']}/{counts['planned']} settled · {counts['judged']} judged · mean {mean_str}"
        if counts["running"] or counts["waiting"]:
            summary += f" · run {counts['running']}"
            if counts["waiting"]:
                summary += f"/wait {counts['waiting']}"
        pill = Pill(summary, eval_data["phase"])
        for index, line in enumerate(render_content(pill, context)):
            styled = StyledLine(line.text, Style(spec["role"]), line.key) if index == 0 else line
            yield from _wrap_line(styled, context.columns)
        return

    columns = context.columns
    t_width = tier_width(context)
    lanes = eval_data.get("lanes") or ()
    selected_lane = _select_lane(eval_data, context.selected_key)
    selected_id = selected_lane["id"] if selected_lane else None
    leading_id = eval_data.get("leading_settled_lane")
    scale = _cohort_scale(eval_data)
    now_ms = eval_data.get("last_event_ms")

    yield from _header_lines(data, eval_data, columns)

    if not lanes:
        yield StyledLine("No evaluation lanes declared", Style.MUTED)
        yield from _footer_lines(eval_data, columns)
        return

    if t_width >= 96 and columns >= 90:
        right_w = max(31, min(42, columns * 38 // 100))
        left_w = columns - right_w - 3
        if left_w >= 50:
            left_lines: list[StyledLine] = [
                StyledLine(_pad("SEED STEP    PROG   REWARD ACH STATE", left_w), Style.HEADING)
            ]
            for lane in lanes:
                left_lines.append(
                    _format_lane_row_wide(
                        lane,
                        selected=(lane["id"] == selected_id),
                        leading=(lane["id"] == leading_id),
                        width=left_w,
                    )
                )
            dist = (
                f"Dist: min {_fmt_num(eval_data.get('cohort_min_reward'))} · "
                f"med {_fmt_num(eval_data.get('cohort_median_reward'))} · "
                f"max {_fmt_num(eval_data.get('cohort_max_reward'))}"
            )
            left_lines.append(StyledLine(_pad("", left_w), Style.NORMAL))
            left_lines.append(StyledLine(_pad(dist, left_w), Style.MUTED))
            if eval_data.get("engine_sha256"):
                left_lines.append(
                    StyledLine(
                        _pad(f"Engine {_short_sha(eval_data['engine_sha256'])} · {eval_data.get('world', 'craftax')}", left_w),
                        Style.MUTED,
                    )
                )
            if selected_lane is not None and selected_lane.get("error_summary"):
                left_lines.append(
                    StyledLine(_pad(f"Selected err: {selected_lane['error_summary']}", left_w), Style.ERROR)
                )

            right_lines = (
                _wide_inspector_lines(data, selected_lane, scale, right_w)
                if selected_lane is not None
                else [StyledLine(_pad("No lane selected", right_w), Style.MUTED)]
            )

            height = max(len(left_lines), len(right_lines))
            yield StyledLine("")
            for idx in range(height):
                l_line = left_lines[idx] if idx < len(left_lines) else StyledLine(" " * left_w, Style.NORMAL)
                r_line = right_lines[idx] if idx < len(right_lines) else StyledLine(" " * right_w, Style.NORMAL)
                r_spans = r_line.spans if isinstance(r_line, CellLine) else (r_line,)
                yield CellLine.compose(
                    StyledLine(l_line.text, l_line.style),
                    StyledLine(" │ ", Style.MUTED),
                    *r_spans,
                    style=l_line.style,
                    key=l_line.key,
                )
            yield StyledLine("")
            yield from _footer_lines(eval_data, columns)
            return

    if t_width >= 80 and columns >= 74:
        hdr_left = " SEED     STEP  PROG    REWARD  ACH  "
        hdr_right = " AGE"
        hdr_mid = _pad("STATE / LATEST UNLOCK", max(8, columns - cell_width(hdr_left) - cell_width(hdr_right)))
        yield StyledLine(_clip_ellipsis(hdr_left + hdr_mid + hdr_right, columns), Style.HEADING)
        for lane in lanes:
            yield _format_lane_row_80(
                lane,
                selected=(lane["id"] == selected_id),
                leading=(lane["id"] == leading_id),
                columns=columns,
                now_ms=now_ms,
            )
        if selected_lane is not None:
            yield StyledLine("")
            yield from _compact_inspector_lines(selected_lane, scale, columns, show_chronology=True)
        yield StyledLine("")
        yield from _footer_lines(eval_data, columns)
        return

    yield StyledLine(fit_cells("SEED STEP    REWARD ACH STATE", columns), Style.HEADING)
    for lane in lanes:
        yield _format_lane_row_48(
            lane,
            selected=(lane["id"] == selected_id),
            leading=(lane["id"] == leading_id),
            columns=columns,
        )
    if selected_lane is not None:
        yield StyledLine("")
        yield from _compact_inspector_lines(selected_lane, scale, columns, show_chronology=False)
    yield StyledLine("")
    yield from _footer_lines(eval_data, columns)


def render_eval_widget(widget: str, data: dict[str, Any], context) -> Iterator[StyledLine]:
    """Optional widget entrypoint (eval spec already renders the full cohesive layout)."""
    del widget, data, context
    return iter(())
