"""Glyph's semantic projection for frames validated by the runtime."""

import textwrap

from synth_code.cells import fit_cells
from synth_code.views import Style, StyledLine


def lines(frame, width):
    width = max(1, width)

    def line(value, style=Style.NORMAL):
        return StyledLine(fit_cells(value, width).rstrip(), style)

    yield line(f"Portal · r{frame['revision']}   {frame['title']}", Style.HEADING)
    i = frame["index"]
    yield line(f"{i + 1}/{len(frame['names'])}   {frame['names'][i]}", Style.WARNING)
    for i, b in enumerate(frame["blocks"]):
        yield line(f"{i}  {b['label']}", Style.HEADING)
        if b["kind"] == "graph":
            names = [node["name"] for node in b["nodes"]]
            link = " → " if b["directed"] else " — "
            body = (
                "    ".join(names)
                + "    |    "
                + ", ".join(f"{names[a]}{link}{names[z]}" for a, z in b["edges"])
            )
        elif b["kind"] == "table":
            sizes = [max(map(len, col)) for col in zip(*b["rows"], strict=True)]
            aligned = sum(sizes) + 2 * (len(sizes) - 1) <= width
            for row in b["rows"]:
                label = (
                    "  ".join(cell.ljust(n) for cell, n in zip(row, sizes, strict=True))
                    if aligned
                    else " · ".join(row)
                )
                for part in textwrap.wrap(label, width):
                    yield line(part)
            continue
        elif b["kind"] == "choice":
            body = "   ".join(
                ("● " if j == b["selected"] else "○ ") + x
                for j, x in enumerate(b["options"])
            )
        elif b["kind"] == "slider":
            body = f"{b['number']}   [{b['min']} … {b['max']}]"
        elif b["kind"] == "form":
            body = b.get("answer") or "—"
        else:
            body = b["value"]
        for part in textwrap.wrap(body, width):
            yield line(part)
