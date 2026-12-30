"""Owner commands for the conversation's live views and read-only job blocks."""
from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime

from .client import Client
from .inline_views import COMMAND, InlineKind, InlineView, decode, exact, read_views, show_view
from .panel_pill import face_text

__all__ = ["page"]

_EXPECTED = "Expected /views [NUMBER|block NUMBER|open NUMBER|close NUMBER]"


def page(client: Client, words: Sequence[str]) -> str:
    if client.viewer is not None:
        raise ValueError("Live views require the owner terminal")
    if len(words) == 2 and words[0] == "block":
        return _job_block(client, words[1])
    placed = read_views(client)
    if placed is None:
        raise ValueError("The live views of this run could not be read")
    views = [view for held in placed.values() for view in held]
    match words:
        case []:
            return _list(views)
        case ["open" | "close" as verb, at]:
            view = _chosen(views, at)
            show_view(client, view.id, verb == "open")
            return f"{'Opened' if verb == 'open' else 'Closed'} · {view.title}"
        case [at]:
            return _values(_chosen(views, at))
    raise ValueError(_EXPECTED)


def _chosen(views: Sequence[InlineView], at: str) -> InlineView:
    if not (at.isascii() and at.isdigit() and len(at) <= 3):
        raise ValueError(_EXPECTED)
    if not 1 <= int(at) <= len(views):
        raise ValueError(f"No live view {at}: there are {len(views)}")
    return views[int(at) - 1]


def _list(views: Sequence[InlineView]) -> str:
    now = datetime.now().astimezone()
    lines = [f"{at} · {face_text(view.face(), now)}{'' if view.shown else ' · closed'}" for at, view in enumerate(views, 1)]
    return "\n".join([f"Live views · {len(views)}", *lines])


def _values(view: InlineView) -> str:
    lines = [f"{view.title} · {view.state.value} · {view.source}"]
    for series in view.series:
        lines += ["", f"{series.name} · {exact(series.last, series.unit)}",
                  f"min {exact(series.min)} · max {exact(series.max)} · {series.readings} reading{'' if series.readings == 1 else 's'}"]
    if view.updated is not None:
        lines += ["", f"Updated {view.updated.astimezone():%d %b %Y %H:%M:%S}"]
    return "\n".join(lines)


def _progress(client: Client, run: str, at: str) -> tuple[int, InlineView, tuple[int, ...]]:
    raw = client.send(COMMAND)
    revision, placed = decode(raw, run)
    views = [item for group in placed.values() for item in group]
    view = _chosen(views, at)
    if (type(revision) is not int or revision < 0 or type(raw["omitted"]) is not int or raw["omitted"] != 0
            or sum(other.id == view.id for other in views) != 1 or not view.id or not view.shown
            or not re.fullmatch(r"job-[0-9a-f]{32}", view.source) or not all(view.step)
            or type(view.seq) is not int or view.seq <= 0 or view.kind is not InlineKind.PROGRESS
            or view.fields != ("completed", "total") or tuple(item.name for item in view.series) != view.fields):
        raise ValueError("Unavailable job progress")
    done, total = view.series
    if done.unit != total.unit or done.unit not in ("", "tasks"):
        raise ValueError("Different job progress units")
    counts = []
    for series in view.series:
        value = series.last
        if (type(series.readings) is not int or series.readings <= 0
                or not isinstance(value, (int, float)) or isinstance(value, bool)
                or not 0 <= value <= 10**15 or int(value) != value):
            raise ValueError("Missing job count")
        counts.append(int(value))
    if not counts[1] or counts[0] > counts[1]:
        raise ValueError("Invalid job counts")
    return revision, view, tuple(counts)


def _job_block(client: Client, at: str) -> str:
    """Render a snapshot without publishing it to the graph or its session scripts."""
    from .block_view import block_text
    from .blocks import BlockId, BlockKind, Panel, PanelRow, new_block

    run, state, connection = client.run, client.state, client.event_connection

    def attached() -> bool:
        return (client.viewer is None and client.run == run and client.state == state
                and connection is not None and client.event_connection is connection)

    if not attached():
        raise ValueError("Job block unavailable")
    try:
        revision, chosen, _ = _progress(client, run, at)
        if not attached():
            raise ValueError("Session changed")
        # Recheck the numbered selection. Live counts can change without a new definition.
        current, view, counts = _progress(client, run, at)
        if (current != revision or view.id != chosen.id or view.source != chosen.source
                or view.step != chosen.step or view.seq != chosen.seq or view.title != chosen.title
                or view.series[0].unit != chosen.series[0].unit):
            raise ValueError("Job selection changed")
        rows = tuple(PanelRow(label, value) for label, value in zip(("Completed", "Total"), counts, strict=True))
        panel = Panel(view.title, view.state.value, view.series[0].unit, BlockKind.BARS, rows)
        block = new_block(BlockId(view.id), panel)
        text = "\n".join((*block_text(block), f"{view.state.value} · {view.source}"))
    except (OSError, ValueError, TypeError, OverflowError) as error:
        raise ValueError("Job block unavailable") from error
    if not attached():
        raise ValueError("Job block unavailable")
    return text
