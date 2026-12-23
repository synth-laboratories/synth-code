"""Draw a swarm's workers, the results its critic and scores disagree on, and what each did."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence

from synth_code.labels import said_words
from synth_code.views import Style, StyledLine

from .optimizer_views import (
    _disposition_style,
    _format_label,
    _format_micros,
    _measurement,
    _row_budget,
    _short_id,
    _wrap_line,
)

__all__ = ["render_conflicts", "render_lane_evidence", "render_worker_lanes"]

_NOW_CHARS = 48


def _conflict_line(row: Mapping) -> str:
    outcome = "promoted" if row["outcome"] == "promoted" else "not promoted"
    found = f"{', '.join(row['workers'])} · {_short_id(row['candidate'])}"
    if len(set(row.get("scores") or ())) > 1:
        scores = " then ".join(_measurement(score) for score in row["scores"])
        return f"{found} scored {scores} · {outcome}"
    leader = _short_id(row["leader"]) if row.get("leader") else "best not recorded"
    return (
        f"{found} {_measurement(row.get('score'))} beat {leader} "
        f"{_measurement(row.get('leader_score'))} · {outcome}"
    )


def _cost(lane: Mapping) -> str:
    """What the worker's steps reported, and how many reported nothing."""
    missing = lane.get("cost_unreported")
    if lane.get("cost_usd") is None:
        return "not reported"
    spent = _format_micros(round(lane["cost_usd"] * 1_000_000))
    return f"{spent} · {missing} step{'s' if missing > 1 else ''} not reported" if missing else spent


def render_worker_lanes(state: Mapping, context) -> Iterator[StyledLine]:
    lanes = state.get("lanes")
    if lanes is None:
        yield StyledLine("Workers unavailable", Style.MUTED)
        return
    if not lanes:
        yield StyledLine("No worker has started", Style.MUTED)
        return
    yield StyledLine("Workers", Style.HEADING)
    # Every worker stays listed: a hidden worker could be the failed one.
    for lane in lanes:
        now = lane.get("activity") or lane.get("failure") or _format_label(lane["state"])
        if len(now) > _NOW_CHARS:
            now = now[: _NOW_CHARS - 1] + "…"  # the inspector shows it in full
        parts = [lane["worker"], f"step {lane['step']}", now]
        if lane.get("best_score") is not None:
            parts.append(f"best {_measurement(lane['best_score'])}")
        if lane.get("cost_usd") is not None:
            parts.append(_cost(lane))
        if failed := sum(attempt["state"] == "failed" for attempt in lane["attempts"]):
            parts.append(f"{failed} failed")
        # Named, because a worker's best score can be one the critic turned down.
        if lane["leads"] and state.get("shared_incumbent"):
            parts.append(f"leads with {_short_id(state['shared_incumbent']['id'])}")
        selected = context.selected_key == lane["worker"]
        style = Style.SELECTED if selected else _disposition_style(lane["state"])
        yield from _wrap_line(StyledLine(" · ".join(parts), style, lane["worker"]), context.columns)
    if state.get("rows_not_shown"):
        yield StyledLine(f"Older rows not shown {state['rows_not_shown']}", Style.MUTED)


def render_conflicts(conflicts: Sequence[Mapping] | None, context) -> Iterator[StyledLine]:
    if conflicts is None:
        yield StyledLine("Conflicts unavailable", Style.MUTED)
        return
    if not conflicts:
        yield StyledLine("Conflicts 0", Style.MUTED)
        return
    yield StyledLine(f"Conflicts {len(conflicts)}", Style.HEADING)
    for row in conflicts[-_row_budget(context):]:
        style = Style.SELECTED if context.selected_key == row["id"] else Style.WARNING
        yield from _wrap_line(StyledLine(_conflict_line(row), style, row["id"]), context.columns)


def render_lane_evidence(
    state: Mapping, selected: str | None, run: str | None, columns: int
) -> Iterator[StyledLine]:
    """The chosen worker's attempts or the chosen conflict; nothing for any other selection."""
    lane = next((row for row in state.get("lanes") or () if row["worker"] == selected), None)
    conflict = next((row for row in state.get("conflicts") or () if row["id"] == selected), None)
    if lane is not None:
        yield StyledLine(f"Worker {lane['worker']}", Style.HEADING)
        yield from _wrap_line(StyledLine(f"Model · {lane.get('model') or 'not recorded'}"), columns)
        yield from _wrap_line(StyledLine(f"Cost · {_cost(lane)}"), columns)
        for attempt in lane["attempts"]:
            score = attempt.get("score")
            parts = [attempt["slot"], _format_label(attempt["state"])]
            parts.append("no score" if score is None else _measurement(score))
            yield from _wrap_line(
                StyledLine(" · ".join(parts), _disposition_style(attempt["state"])), columns
            )
            for label in ("change", "failure"):
                if attempt.get(label):
                    yield from _wrap_line(StyledLine(f"{label.title()} · {attempt[label]}"), columns)
            yield from _wrap_line(
                StyledLine(f"Run event · {attempt['source_event_seq']}", Style.MUTED), columns
            )
    elif conflict is not None:
        yield StyledLine("Conflict", Style.HEADING)
        yield from _wrap_line(StyledLine(_conflict_line(conflict), Style.WARNING), columns)
        reviewer = conflict.get("reviewer") or "reviewer not recorded"
        yield from _wrap_line(
            StyledLine(f"Critic · {said_words(conflict['verdict'])} · {said_words(conflict['reason'])} · {reviewer}"), columns
        )
        if conflict["outcome"] == "not_promoted" and conflict.get("leader"):
            yield from _wrap_line(StyledLine(f"Kept · {conflict['leader']}"), columns)
        yield from _wrap_line(
            StyledLine(f"Run event · {conflict['source_event_seq']}", Style.MUTED), columns
        )
    else:
        return
    if run is not None:
        yield from _wrap_line(StyledLine(f"Run ID · {run}", Style.MUTED), columns)
