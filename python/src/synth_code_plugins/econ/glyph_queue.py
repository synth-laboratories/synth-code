"""Native Glyph layout for the queue witness, with a shared arrival clock."""

from __future__ import annotations

from synth_code.views import CellLine, Style, StyledLine

from .projection import value_at

DIM = Style.MUTED
BRAND = Style.HEADING
GREEN = Style.ADDED
GOLD = Style.WARNING
COLORS = (GREEN, BRAND, GOLD, Style.NORMAL)


def _line(*parts):
    return CellLine.compose(*(StyledLine(text, style) for text, style in parts if text))


def _number(value):
    return f"{value:.3f}".rstrip("0").rstrip(".")


def _plot(series, start, stop, clock, width, height):
    """Sample each affine path in a common viewport. The thin rail marks the playhead."""
    samples = []
    column = round((clock - start) * (width - 1) / (stop - start))
    for row in series:
        points = [(point["x"], point["y"]) for point in row["points"]]
        samples.append(
            [
                float(
                    value_at(
                        points,
                        clock
                        if i == column
                        else start + (stop - start) * i / (width - 1),
                    )
                )
                for i in range(width)
            ]
        )
    # Include exact breakpoints even when a narrow terminal samples on either side of the peak.
    knots = [
        point["y"]
        for row in series
        for point in row["points"]
        if start <= point["x"] <= stop
    ]
    low = min([min(row) for row in samples] + knots)
    high = max([max(row) for row in samples] + knots)
    scale = high - low or 1
    coords = [
        [round((high - y) * (height - 1) / scale) for y in row] for row in samples
    ]
    for r in range(height):
        parts = [(f"{_number(high - scale * r / (height - 1)):>8} ┤", DIM)]
        for i in range(width):
            hits = [k for k, ys in enumerate(coords) if ys[i] == r]
            if hits:
                glyph = "◆" if i == column else "━" if len(hits) == 1 else "═"
                style = COLORS[hits[0]] if len(hits) == 1 else Style.NORMAL
                path = coords[hits[0]]
                if i != column and i and path[i - 1] > r:
                    glyph = "╭"
                elif i != column and i + 1 < width and path[i + 1] < r:
                    glyph = "╯"
            elif i == column:
                glyph, style = "┊", GOLD
            else:
                glyph, style = ("·" if r % 2 == 0 and i % 3 == 0 else " "), DIM
            if parts[-1][1] == style:
                parts[-1] = (parts[-1][0] + glyph, style)
            else:
                parts.append((glyph, style))
        yield _line(*parts)
    a, b, c = (_number(v) for v in (start, (start + stop) / 2, stop))
    yield StyledLine(" " * 10 + a + b.center(max(0, width - len(a) - len(c))) + c, DIM)


def _track(width, fraction):
    x = min(width - 1, max(0, round(fraction * (width - 1))))
    return _line(("━" * x, GREEN), ("◆", GOLD), ("─" * (width - 1 - x), DIM))


def _network(focus, width):
    """Route a chain and its parallel or skipping arcs on disjoint horizontal tracks."""
    routes = focus["routes"]
    nodes = list(dict.fromkeys(name for e in routes for name in (e["tail"], e["head"])))
    if len(nodes) < 2 or width // len(nodes) < 10 or any(len(n) > 3 for n in nodes):
        return []
    step = (width - 8) // (len(nodes) - 1)
    if step < 13:
        return []
    occupied = [set() for _ in range(5)]
    paths = []
    for i, e in enumerate(routes):
        a, b = nodes.index(e["tail"]), nodes.index(e["head"])
        if b <= a or len(e["id"]) > 4:
            return []
        span = set(range(a, b))
        levels = (0, -1, 1, -2, 2) if b == a + 1 else (-1, 1, -2, 2)
        lane = next((k for k in levels if not occupied[k].intersection(span)), None)
        if lane is None:
            return []
        occupied[lane].update(span)
        paths.append((i, 3 + a * step, 3 + b * step, lane))
    grid = [[(" ", DIM)] * width for _ in range(7)]
    for i, x, y, lane in sorted(paths, key=lambda p: abs(p[3])):
        chosen = i == focus["index"]
        style = GOLD if chosen else DIM
        row = 3 + lane
        if lane:
            x += 2 - abs(lane)
            y -= 2 - abs(lane)
            if abs(lane) == 2:
                j = 3 + lane // 2
                for pos in (x, y):
                    if grid[j][pos][0] not in (" ", "─", "━"):
                        return []
                    grid[j][pos] = ("╫" if grid[j][pos][0] != " " else "│", style)
            grid[row][x] = ("╰" if lane > 0 else "╭", style)
            grid[row][y] = ("╯" if lane > 0 else "╮", style)
        else:
            x += 2
            y -= 2
            grid[row][x] = ("─", style)
            grid[row][y] = ("▶", style)
        for j in range(x + 1, y):
            grid[row][j] = ("━" if chosen else "─", style)
        if lane:
            grid[row][y - 1] = ("▶", style)
        text = " " + routes[i]["id"] + " "
        for j, ch in enumerate(text, (x + y - len(text)) // 2 + 1):
            grid[row][j] = (ch, Style.SELECTED if chosen else Style.NORMAL)
    for i, name in enumerate(nodes):
        for j, ch in enumerate(name.center(3)):
            grid[3][2 + i * step + j] = (ch, BRAND)
    return [_line(*row) for row in grid[1:6] if any(ch != " " for ch, _ in row)]


def _compare(cursor, series):
    yield _line(
        ("  RATE", DIM),
        ("ARRIVED".rjust(14), DIM),
        ("QUEUED".rjust(12), DIM),
        ("WAIT".rjust(12), DIM),
        ("EXIT".rjust(12), DIM),
        ("FINISH".rjust(12), DIM),
    )
    for i, (row, case) in enumerate(zip(series, cursor["cases"], strict=True)):
        finish = row["points"][-1]["x"]
        exit_time = cursor["clock"] + case["wait"] + cursor["delay"]
        yield _line(
            ("  " + row["label"].removeprefix("Rate ")[:4].ljust(4), COLORS[i]),
            (
                f"{case['arrived']:14.3f}{case['queued']:12.3f}{case['wait']:12.3f}{exit_time:12.3f}",
                Style.NORMAL,
            ),
            (f"{finish:12.3f}", COLORS[i]),
        )


def queue_lines(data, ctx):
    cursor = data["cursor"]
    focus = cursor["focus"]
    series = data["series"]
    width = min(140, ctx.columns)
    clock = cursor["clock"]
    first = min(row["points"][-1]["x"] for row in series)
    end = max(row["points"][-1]["x"] for row in series)
    start = max(0, end - max(2 * (end - first), end * 0.003)) if focus["zoom"] else 0
    edge = focus["routes"][focus["index"]]
    title = f"{data['project']}   /   Queue witness   ·   {data['visibility']}"
    mass = f"Mass {cursor['mass']:g}   ·   {cursor['edges']} edges"
    yield _line((title, BRAND), (mass.rjust(max(0, width - len(title))), DIM))
    gap = (
        series[1]["points"][-1]["x"] - series[0]["points"][-1]["x"]
        if len(series) == 2
        else None
    )
    stats = []
    for i, row in enumerate(series):
        stats.extend(
            [
                (row["label"] + "  ", COLORS[i]),
                (_number(row["points"][-1]["x"]) + "    ", Style.NORMAL),
            ]
        )
    if gap is not None:
        stats.append((f"Δ finish  {gap:+.6g}", GOLD))
    yield _line(*stats)
    yield StyledLine("─" * width, DIM)
    mode = "Final interval" if focus["zoom"] else "Full horizon"
    title = f"{'▶' if focus['playing'] else 'Ⅱ'}  Clock  {clock:.3f}"
    yield _line((title, GOLD), (mode.rjust(width - len(title)), DIM))
    yield _track(width, (clock - start) / (end - start))
    yield StyledLine("")
    yield _line(("Cumulative arrivals", Style.NORMAL), ("    mass × clock", DIM))
    diagram = _network(focus, width) if ctx.rows >= 28 else []
    backlog = ctx.rows >= 21 + len(series)
    reserved = (
        12
        + len(series)
        + max(0, len(diagram) - 1)
        + (2 + len(series) if backlog else 0)
    )
    h = max(3, min(14, ctx.rows - reserved))
    yield from _plot(series, start, end, clock, width - 10, h)
    yield StyledLine("")
    names = focus["routes"]
    selected = focus["index"]
    count = max(1, width // 6)
    offset = max(0, min(selected - count // 2, len(names) - count))
    if diagram:
        yield from diagram
    else:
        yield _line(
            *[
                (
                    f" {route['id'][:4]} ".ljust(6),
                    Style.SELECTED if i == selected else DIM,
                )
                for i, route in enumerate(names[offset : offset + count], offset)
            ]
        )
    yield _line(
        (f"{edge['tail']} → {edge['head']}  ", BRAND),
        (f" capacity {cursor['capacity']:g}   ·   transit {cursor['delay']:g}", DIM),
    )
    yield from _compare(cursor, series)
    if backlog:
        yield StyledLine("")
        yield _line(("Backlog   ", Style.NORMAL), ("full horizon", DIM))
        from .panel import _strip

        ceiling = max(max(case["history"]) for case in cursor["cases"])
        for i, (row, case) in enumerate(zip(series, cursor["cases"], strict=True)):
            strip = _strip(
                ctx, row["label"], case["history"], ceiling, min(41, width - 25)
            )
            yield _line(
                (row["label"].ljust(12), COLORS[i]),
                (strip, COLORS[i]),
                (f"  {case['queued']:.3f}", Style.NORMAL),
            )
