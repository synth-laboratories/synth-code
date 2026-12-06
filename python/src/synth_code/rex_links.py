"""Link displayed trial rows only when a durable fact contains that exact trial."""

import os
import re
import sys

_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,94}")


def trial_links(run, source, lines):
    if not _KEY.fullmatch(run) or source.fact_sequence < 1:
        return {}
    facts = {
        row.get("id"): row
        for row in source.fact.get("trials", ())
        if isinstance(row, dict)
    }
    visible = {
        row.get("id"): row
        for row in source.live.get("trials", facts.values())
        if isinstance(row, dict)
    }
    links = {}
    for index, line in enumerate(lines, 1):
        key = line.key
        if (
            key
            and _KEY.fullmatch(key)
            and key in facts
            and visible.get(key) == facts[key]
        ):
            links[index] = f"synth://trial/{run}/{key}@rev={source.fact_sequence}"
    return links


def paint(stream, lines, links, previous, columns):
    """Curses counts cells; OSC metadata must be applied after its frame flush."""
    from .view import fit_cells

    if (
        sys.platform != "darwin"
        or os.environ.get("TERM_PROGRAM") != "rex"
        or not stream.isatty()
    ):
        return
    chunks = []
    for row in sorted(previous | links.keys()):
        if row <= len(lines):
            text = lines[row - 1].text
            if all(c.isprintable() for c in text):
                uri = links.get(row, "")
                chunks.append(
                    f"\x1b[{row + 1};2H\x1b]8;;{uri}\x1b\\"
                    + fit_cells(text, columns)
                    + "\x1b]8;;\x1b\\"
                )
    if chunks:
        stream.write("\x1b7" + "".join(chunks) + "\x1b8")
        stream.flush()
