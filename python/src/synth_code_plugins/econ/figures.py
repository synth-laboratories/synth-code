"""Small, closed economic models. Only calculated numbers and fixed labels enter Glyph."""

from __future__ import annotations

import math

from .backend.synth_econ_project import EconError
from .curves import (
    CURVE_KINDS,
    compile_comparative_statics,
    verify_compiled_figure,
)

__all__ = [
    "CURVE_KINDS",
    "EXAMPLES",
    "SCHEMA",
    "calculate",
    "compile_comparative_statics",
    "figure_lines",
    "projection",
    "verify_compiled_figure",
]

SCHEMA = "synth.econ.figure.v1"
EXAMPLES = {
    "auction": {"bids": [9, 12, 6, 4, 10]},
    "equilibrium": {"demand": [24, 2], "supply": [3, 1]},
    "distribution": {"mass": [1, 3, 8, 7, 3, 2, 1]},
    "matching": {
        "left": [[1, 0, 2], [1, 2, 0], [2, 0, 1]],
        "right": [[2, 1, 0], [1, 0, 2], [1, 2, 0]],
    },
    "comparative": {"demand": [24, 2], "supply": [3, 1]},
}


def _numbers(values, n=None):
    if (
        type(values) is not list
        or not 2 <= len(values) <= 24
        or (n and len(values) != n)
    ):
        raise EconError("Expected a bounded numeric vector")
    if any(
        type(v) not in (int, float) or not 0 <= v <= 10000 or (v and v < 0.001)
        for v in values
    ):
        raise EconError("Invalid figure magnitude")
    return values


def _match(left, right):
    n = len(left) if type(left) is list else 0
    if not 2 <= n <= 12 or type(right) is not list or len(right) != n:
        raise EconError("Expected two equally sized preference matrices")
    for row in left + right:
        if (
            type(row) is not list
            or any(type(v) is not int for v in row)
            or sorted(row) != list(range(n))
        ):
            raise EconError("Preferences must rank each partner once")
    free = list(range(n))
    held = [None] * n
    proposed = [0] * n
    frames = []
    while free:
        i = free.pop(0)
        j = left[i][proposed[i]]
        proposed[i] += 1
        old = held[j]
        if old is None or right[j].index(i) < right[j].index(old):
            held[j] = i
            if old is not None:
                free.append(old)
        else:
            free.append(i)
        frames.append((i, j, held.copy()))
    return frames


def calculate(spec, index=0, selected=0):
    if (
        type(spec) is not dict
        or spec.get("schema") != SCHEMA
        or type(spec.get("kind")) is not str
    ):
        raise EconError("Expected a versioned economic figure")
    kind = spec["kind"]
    if kind in CURVE_KINDS:
        from .curves import curve

        return curve(spec, index, selected)
    if kind not in EXAMPLES or spec.keys() != {"schema", "kind", *EXAMPLES[kind]}:
        raise EconError("Unknown figure or unexpected inputs")
    series = []

    def path(label, points):
        series.append({"label": label, "points": [{"x": x, "y": y} for x, y in points]})

    if kind == "auction":
        bids = _numbers(spec["bids"])
        count = len(bids)
        i = index % count
        rank = sorted(range(count), key=lambda j: (-bids[j], j))
        path("Bid", enumerate(bids, 1))
        title = "Sealed bids · second price"
        detail = f"Winner B{rank[0] + 1}   Payment {bids[rank[1]]:g}   Surplus {bids[rank[0]] - bids[rank[1]]:g}"
        focus = f"B{i + 1}   Bid {bids[i]:g}   Rank {rank.index(i) + 1}"
    elif kind == "distribution":
        mass = _numbers(spec["mass"])
        if not sum(mass):
            raise EconError("At least one outcome needs positive mass")
        p = [v / sum(mass) for v in mass]
        count = len(p)
        i = index % count
        path("Probability", enumerate(p))
        title = "Discrete distribution"
        detail = f"Mean {sum(j * v for j, v in enumerate(p)):.4g}   Total weight {sum(mass):g}"
        focus = f"x = {i}   P(x) {p[i]:.3%}   P(X ≤ x) {sum(p[: i + 1]):.3%}"
    elif kind == "matching":
        frames = _match(spec["left"], spec["right"])
        count = len(frames)
        i = index % count
        a, b, held = frames[i]
        path(
            "Held", [(j + 1, v + 1 if v is not None else 0) for j, v in enumerate(held)]
        )
        title = "Deferred acceptance"
        detail = f"Proposal {i + 1}/{count}   L{a + 1} → R{b + 1}"
        focus = (
            "Stable assignment" if i == count - 1 else f"{held.count(None)} unfilled"
        )
    else:
        a, b = _numbers(spec["demand"], 2)
        c, d = _numbers(spec["supply"], 2)
        if not b or not d or a <= c:
            raise EconError(
                "Positive slopes and demand intercept above supply required"
            )
        count = 21
        i = index % count
        tax = (a - c) * i / 20 if kind == "comparative" else 0
        q = (a - c - tax) / (b + d)
        price = a - b * q
        title = "Tax incidence" if kind == "comparative" else "Competitive equilibrium"
        detail = f"Q* {q:.4g}   Buyer {price:.4g}   Seller {price - tax:.4g}"
        upper = min(a / b, (a - c) / (b + d) * 1.6)
        x = upper * i / 20
        path("Demand", [(0, a), (upper, max(0, a - b * upper))])
        path("Supply + tax", [(0, c + tax), (upper, c + tax + d * upper)])
        focus = (
            f"Tax {tax:.4g}   Revenue {tax * q:.4g}"
            if tax or kind == "comparative"
            else f"Q {x:.4g}   Demand {a - b * x:.4g}   Supply {c + d * x:.4g}"
        )
        if kind == "comparative":
            i = round(q / upper * 20)
    return {
        "series": series,
        "figure": {
            "kind": kind,
            "title": title,
            "focus": focus,
            "detail": detail,
            "index": i,
            "count": count,
        },
    }


def projection(spec, position=0, *, example=False, selected=0):
    data = calculate(spec, position, selected)
    f = data["figure"]
    title = (("Example · " if example else "") + f["title"])[:96]
    return {
        "series": data["series"][:4],
        "figure": [
            f["kind"][:96],
            title,
            f["focus"][:96],
            f["detail"][:96],
            str(f["index"]),
        ],
    }


def _strictly_increasing_x(points):
    return len(points) >= 2 and all(
        points[j + 1]["x"] > points[j]["x"] for j in range(len(points) - 1)
    )


def figure_lines(data, ctx):
    from synth_code.views import Style, StyledLine

    from .glyph_queue import _plot

    if (
        len(data["figure"]) != 5
        or not data["figure"][4].isascii()
        or not data["figure"][4].isdigit()
    ):
        return
    kind, title, focus, detail, index = data["figure"]
    f = {
        "kind": kind,
        "title": title,
        "focus": focus,
        "detail": detail,
        "index": min(144, int(index)),
    }
    width = ctx.columns

    def line(value, style=Style.NORMAL):
        return StyledLine(value[:width], style)

    yield line(f["title"], Style.HEADING)
    yield line(f["detail"])
    yield line(f["focus"], Style.WARNING)
    yield line("")
    points = data["series"][0]["points"]
    if f["kind"] == "polynomial":
        if (
            width >= 32
            and ctx.rows >= 9
            and len(points) == 25
            and f["index"] < 25
            and points[-1]["x"] > points[0]["x"]
        ):
            yield from _plot(
                data["series"][:1],
                points[0]["x"],
                points[-1]["x"],
                points[f["index"]]["x"],
                width - 11,
                min(16, ctx.rows - 6),
            )
        return
    if f["kind"] in CURVE_KINDS:
        plottable = [
            row
            for row in data["series"][:4]
            if _strictly_increasing_x(row["points"])
        ]
        if plottable and width >= 32 and ctx.rows >= 9:
            start = min(row["points"][0]["x"] for row in plottable)
            stop = max(row["points"][-1]["x"] for row in plottable)
            if stop > start:
                cursor_x = (
                    points[f["index"]]["x"]
                    if f["index"] < len(points)
                    else points[-1]["x"]
                )
                cursor_x = min(stop, max(start, cursor_x))
                multi = len(plottable) > 1 and ctx.rows >= 10
                if multi:
                    legend = "   ".join(f"━ {row['label']}" for row in plottable)
                    yield line(legend, Style.ADDED)
                yield from _plot(
                    plottable,
                    start,
                    stop,
                    cursor_x,
                    width - 11,
                    min(16, ctx.rows - (7 if multi else 6)),
                )
        return
    if f["kind"] in ("comparative", "equilibrium"):
        yield line("Price    ━ Demand    ━ Supply + tax", Style.ADDED)
        if width >= 32 and ctx.rows >= 10:
            stop = points[-1]["x"]
            yield from _plot(
                data["series"],
                0,
                stop,
                stop * f["index"] / 20,
                width - 11,
                min(16, ctx.rows - 7),
            )
            yield line("Quantity".rjust(width), Style.MUTED)
        return
    maximum = max(1e-12, max(p["y"] for p in points))
    start = (
        max(0, min(f["index"] - 2, len(points) - max(1, ctx.rows - 4)))
        if f["kind"] != "matching"
        else 0
    )
    for j, p in enumerate(points[start:], start):
        if f["kind"] == "matching":
            partner = f"L{p['y']}" if p["y"] else "open"
            yield line(
                f" R{j + 1:<2}  ──────────  {partner}",
                Style.ADDED if p["y"] else Style.MUTED,
            )
        else:
            active = j == f["index"]
            bar = "━" * math.ceil(max(0, width - 17) * p["y"] / maximum)
            yield line(
                f"{'◆' if active else ' '} {p['x']:>2}  {bar} {p['y']:.4g}",
                Style.WARNING if active else Style.ADDED,
            )
