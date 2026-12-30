"""An optional semantic projection shared by the desktop, terminal and Glyph clients."""

from __future__ import annotations

from itertools import groupby
from typing import Any

from . import ui
from .assemblies import Layout

__all__ = ("PAGE_SIZE", "pages", "tree")
PAGE_SIZE = 8
Document = dict[str, Any]


def _label(value: str) -> str:
    return (
        value
        if len(value.encode()) <= 128
        else value.encode()[:125].decode(errors="ignore") + "…"
    )


def pages(frame: Document) -> int:
    size = max(
        (len(item["rows"]) for item in frame["mounted"].values() if "rows" in item),
        default=0,
    )
    return max(1, (size + PAGE_SIZE - 1) // PAGE_SIZE)


def _rows(rows: list[Document], detail: bool) -> ui.Node:
    result = []
    for row in rows:
        label = ("* " if row["focused"] else "") + row["id"]
        if detail:
            result.append(
                ui.row(
                    ui.metric(label, "r" + str(row["revision"])),
                    ui.metric("Attempt", row["attempt"]),
                    ui.metric("Seed", row["seed"]),
                    ui.metric("Result", _label(row["reason"] or row["status"])),
                )
            )
        else:
            result.append(
                ui.row(
                    ui.metric(label, _label(row["name"])),
                    ui.metric("Status", row["status"]),
                    ui.metric("Reward", row["reward"]),
                    ui.metric("Seed", row["seed"]),
                )
            )
    return ui.column(*result) if result else ui.metric("Rows", 0)


def _plot(plot: Document) -> ui.Node:
    series = []
    for (run, _attempt, _revision, _part), items in groupby(
        plot["points"], lambda p: (p["run"], p["attempt"], p["revision"], p["part"])
    ):
        series.append(
            ui.line(
                list(items),
                x="x",
                y="reward",
                title=_label(run + " · " + plot["title"]),
            )
        )
    if len(series) > PAGE_SIZE:
        raise ValueError("Chart page exceeds limit")
    return ui.column(*series) if series else ui.metric(plot["title"], "No observations")


def tree(layout: Layout, frame: Document, *, page: int = 0) -> ui.Node:
    if (
        layout.digest != frame["digest"]
        or type(page) is not int
        or not 0 <= page < pages(frame)
    ):
        raise ValueError("Frame or page changed")
    start = page * PAGE_SIZE
    refs = frame["selection"][start : start + PAGE_SIZE]
    result = [
        ui.row(
            ui.metric("Revision", frame["revision"]),
            ui.metric("Selected", len(frame["selection"])),
            ui.metric("Page", f"{page + 1}/{pages(frame)}"),
        )
    ]
    for name, data in frame["mounted"].items():
        kind = layout.resolve(name, public=False).strategy
        if kind == "component.records_v1":
            result.append(_rows(data["rows"][start : start + PAGE_SIZE], False))
        if kind == "component.detail_v1" and refs:
            result.append(_rows(data["rows"][start : start + PAGE_SIZE], True))
        if kind == "component.reward_v1" and refs:
            from .references import Ref

            allowed = {Ref.decode(ref).object_id for ref in refs}
            points = [p for p in data["points"] if p["run"] in allowed]
            result.append(_plot({**data, "points": points}))
        if kind == "action.compare_v1":
            if "unavailable" in data:
                result.append(ui.metric("Comparison", data["unavailable"]))
            else:
                result.append(
                    ui.metric(
                        _label(" → ".join(data["runs"]) + " · Δ reward"),
                        data["difference"],
                    )
                )
    return ui.decode(ui.column(*result).wire())
