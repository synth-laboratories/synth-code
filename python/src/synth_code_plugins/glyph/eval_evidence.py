"""Full structured trajectory and receipt evidence inspector for one selected eval lane."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from synth_code.views import Style, StyledLine
from synth_code.views.model import CellLine

from .eval_views import (
    _TILE_STYLES,
    _cohort_scale,
    _fmt_num,
    _fmt_reward,
    _fmt_tokens,
    _fmt_usd,
    _lane_glyph,
    _lane_style,
    _lookup_lane_map,
    _select_lane,
    _sparkline,
    _wrap_line,
)

__all__ = ["render_eval_evidence"]


def render_eval_evidence(data: dict[str, Any], context) -> Iterator[StyledLine]:
    """Render full structured trajectory, achievements, map, and receipts for one seed lane."""
    eval_data = data.get("eval")
    if not isinstance(eval_data, dict):
        yield StyledLine("Eval evidence unavailable", Style.MUTED)
        return
    lane = _select_lane(eval_data, context.selected_key)
    if lane is None:
        yield StyledLine("No evaluation lanes available", Style.MUTED)
        return

    columns = context.columns
    scale = _cohort_scale(eval_data)
    model = eval_data.get("model_returned") or eval_data.get("model") or "eval"
    effort = eval_data.get("effort")
    effort_tag = f" ({effort})" if effort and effort != "none" else ""
    yield from _wrap_line(
        StyledLine(f"◈ Eval Evidence · {lane['id']} · {model}{effort_tag}", Style.HEADING),
        columns,
    )

    # 1. Lane lifecycle & identity
    yield StyledLine("")
    yield StyledLine("Lane & lifecycle", Style.HEADING)
    glyph = _lane_glyph(lane)
    stop = lane.get("stop_reason") or lane["status"]
    elig = (
        "eligible"
        if lane.get("benchmark_eligible") is True
        else "ineligible"
        if lane.get("benchmark_eligible") is False
        else "eligibility pending"
    )
    finality = lane.get("finality") or "provisional"
    status_style = _lane_style(lane, selected=False)
    yield from _wrap_line(
        StyledLine(
            f"Seed {lane['seed']} · {glyph} {lane['status']} · Stop: {stop} · {elig} · {finality}",
            status_style,
        ),
        columns,
    )
    if lane.get("waiting_on"):
        yield from _wrap_line(StyledLine(f"Waiting on: {lane['waiting_on']}", Style.WARNING), columns)
    att_parts = [f"Attempts {lane['attempt_count']}"]
    if lane.get("attempt_id"):
        att_parts.append(f"attempt {lane['attempt_id'][:12]}…")
    if lane.get("prior_attempt"):
        att_parts.append(f"retry of {lane['prior_attempt'][:12]}…")
    yield from _wrap_line(StyledLine(" · ".join(att_parts), Style.MUTED), columns)

    # 2. Reward & progress
    yield StyledLine("")
    yield StyledLine("Reward & trajectory", Style.HEADING)
    rew_val = lane.get("reward")
    rew_str = _fmt_reward(rew_val, lane["reward_state"], width=None)
    if lane["reward_state"] == "measured":
        rew_line = f"Reward {rew_str} (settled measured judgment)"
        rew_style = Style.ADDED if (rew_val is not None and rew_val > 0) else Style.NORMAL
    elif lane["reward_state"] == "provisional":
        rew_line = f"Reward {rew_str} (provisional checkpoint observation)"
        rew_style = Style.WARNING
    else:
        reason = lane.get("unavailable_reason") or "unavailable"
        blame = lane.get("unavailable_blame") or "unknown"
        rew_line = f"Reward unavailable ({reason}, blame: {blame})"
        rew_style = Style.ERROR if lane["status"] in {"error", "lost"} else Style.WARNING
    yield from _wrap_line(StyledLine(rew_line, rew_style), columns)

    step_str = (
        f"Steps {lane['step']}/{lane['max_steps']}"
        if lane.get("max_steps")
        else f"Steps {lane['step']}"
    )
    lvl_str = f" · Floor L{lane['level']}" if lane.get("level") is not None else ""
    act_str = f" · Action {lane['action']}" if lane.get("action") else ""
    delta = lane.get("reward_delta")
    delta_str = f" · Last Δ {delta:+.2f}" if delta is not None else ""
    traj_prefix = "Pre-failure (provisional): " if lane["reward_state"] == "unavailable" else ""
    yield from _wrap_line(StyledLine(f"{traj_prefix}{step_str}{lvl_str}{act_str}{delta_str}"), columns)
    spark = _sparkline(
        lane.get("reward_history") or [],
        scale[0],
        scale[1],
        min(24, max(8, columns - 16)),
    )
    curve_label = "Pre-failure curve" if lane["reward_state"] == "unavailable" else "Reward curve"
    yield from _wrap_line(
        StyledLine(
            f"{curve_label} {spark} (scale {_fmt_num(scale[0])}…{_fmt_num(scale[1])})",
            Style.MUTED,
        ),
        columns,
    )

    # 3. Achievement chronology
    yield StyledLine("")
    yield StyledLine("Achievements", Style.HEADING)
    ach_def = eval_data.get("achievement_definition") or "unique engine achievements unlocked per episode"
    yield from _wrap_line(StyledLine(f"Count {lane['achievement_count']} ({ach_def})", Style.MUTED), columns)
    unlocks = lane.get("unlock_history") or ()
    frame_base = lane["frame_rel"].rsplit("/", 1)[0] if lane.get("frame_rel") and "/" in lane["frame_rel"] else None
    ckpt_base = lane["checkpoint_rel"].rsplit("/", 1)[0] if lane.get("checkpoint_rel") and "/" in lane["checkpoint_rel"] else None
    if unlocks:
        omitted = lane["achievement_count"] - len(unlocks)
        if omitted > 0:
            yield from _wrap_line(
                StyledLine(f"  … {omitted} earlier achievements omitted (showing latest {len(unlocks)})", Style.MUTED),
                columns,
            )
        for entry in unlocks:
            s_num = entry["step"]
            receipt_bits = []
            frame_ref = entry.get("frame_rel") or (f"{frame_base}/{s_num:05d}.png" if frame_base else None)
            ckpt_ref = entry.get("checkpoint_rel") or (f"{ckpt_base}/{s_num:05d}.json.gz" if ckpt_base else None)
            if frame_ref:
                receipt_bits.append(frame_ref.split("/", 2)[-1])
            if ckpt_ref:
                cp_name = ckpt_ref.split("/")[-1]
                sha = entry.get("checkpoint_sha256")
                receipt_bits.append(f"{cp_name} ({sha[:8]})" if sha else cp_name)
            suffix = f" · {' · '.join(receipt_bits)}" if receipt_bits else ""
            yield from _wrap_line(
                StyledLine(f"  step {s_num:>4} · {entry['name']}{suffix}", Style.ADDED),
                columns,
            )
    elif lane.get("achievements"):
        yield from _wrap_line(StyledLine("  " + ", ".join(lane["achievements"]), Style.ADDED), columns)
    else:
        yield StyledLine("No achievements unlocked", Style.MUTED)

    # 4. Craftax map & exact frame/checkpoint receipts
    yield StyledLine("")
    yield StyledLine("Frame & checkpoint receipts", Style.HEADING)
    frame_map = _lookup_lane_map(data, lane)
    rows = frame_map.get("rows") if frame_map else None
    if isinstance(rows, list) and len(rows) == 9 and all(isinstance(r, str) and len(r) == 9 for r in rows):
        m_step = frame_map.get("step")
        yield from _wrap_line(
            StyledLine(
                f"Craftax map · {lane['id']} · step {m_step if m_step is not None else lane['step']}",
                Style.HEADING,
            ),
            columns,
        )
        wide_tiles = columns >= 30
        inner_w = 27 if wide_tiles else 19
        yield StyledLine("┌" + "─" * inner_w + "┐", Style.MUTED)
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
            yield CellLine.compose(*spans)
        yield StyledLine("└" + "─" * inner_w + "┘", Style.MUTED)
        yield from _wrap_line(
            StyledLine("Legend: P you · T tree · o stone · c coal · i iron · d diamond · a table · F furnace · Z mob · > ladder", Style.MUTED),
            columns,
        )
    else:
        yield StyledLine("Craftax map unavailable for this lane", Style.MUTED)

    if lane.get("frame_rel"):
        yield from _wrap_line(StyledLine(f"Head frame: {lane['frame_rel']}"), columns)
    if lane.get("checkpoint_rel"):
        cp_sha = lane.get("checkpoint_sha256") or "—"
        yield from _wrap_line(
            StyledLine(f"Head checkpoint: {lane['checkpoint_rel']} (sha256:{cp_sha[:16]}…)"),
            columns,
        )
    if lane.get("result_rel"):
        res_sha = lane.get("result_sha256") or "—"
        yield from _wrap_line(
            StyledLine(f"Result: {lane['result_rel']} (sha256:{res_sha[:16]}…)"),
            columns,
        )
    if eval_data.get("engine_sha256"):
        yield from _wrap_line(
            StyledLine(f"Engine binary: sha256:{eval_data['engine_sha256'][:16]}…", Style.MUTED),
            columns,
        )

    # 5. Usage, cost & failures
    yield StyledLine("")
    yield StyledLine("Usage & failures", Style.HEADING)
    usage_parts = []
    if lane.get("calls") is not None:
        usage_parts.append(f"Calls {lane['calls']}")
    if lane.get("prompt_tokens") is not None or lane.get("completion_tokens") is not None:
        usage_parts.append(
            f"Tokens {_fmt_tokens(lane.get('prompt_tokens'))} in / {_fmt_tokens(lane.get('completion_tokens'))} out"
        )
    usage_parts.append(_fmt_usd(lane.get("estimated_usd"), lane.get("cost_basis")))
    yield from _wrap_line(StyledLine(" · ".join(usage_parts), Style.MUTED), columns)
    if lane.get("error_summary"):
        yield from _wrap_line(StyledLine(f"Failure: {lane['error_summary']}", Style.ERROR), columns)
    elif lane["status"] in {"error", "lost", "in_doubt"}:
        yield from _wrap_line(
            StyledLine(f"Failure: {lane.get('stop_reason') or lane['status']}", Style.ERROR),
            columns,
        )
    else:
        yield StyledLine("No failure recorded", Style.MUTED)
