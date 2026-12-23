"""Render bounded Econ observations using the native registered Glyph views."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from dataclasses import replace
from html import escape
from itertools import islice
from pathlib import Path
from urllib.parse import unquote, urlsplit

from synth_code.labels import said_words
from synth_code.views import (
    CellLine,
    Point,
    Scatter,
    Series,
    Style,
    StyledLine,
    Table,
    TableRow,
)
from synth_code.views.primitives import render_content

from synth_code_plugins._sdk.contracts import Health
from synth_code_plugins._sdk.records import record, sequence, text

__all__ = ["follow", "panel_markup", "present", "responsive"]

_GATES = (
    "statement",
    "compile",
    "replay",
    "economic",
    "mathematical",
    "didactic",
    "publication",
)
_STATUS = {"type": "string", "enum": ["accepted", "rejected", "pending", "stale"]}
_NUMBER = {"type": "number"}
_POINT = record(("x", "y"), x=_NUMBER, y=_NUMBER)
_SERIES = record(("label", "points"), label=text(80), points=sequence(_POINT, 33))
_CASE = record(
    ("arrived", "queued", "wait", "history"),
    arrived=_NUMBER,
    queued=_NUMBER,
    wait=_NUMBER,
    history=sequence(_NUMBER, 41),
)
_ROUTE = record(("id", "tail", "head"), id=text(24), tail=text(24), head=text(24))
_FOCUS = record(
    ("index", "routes", "zoom", "playing"),
    index={"type": "integer"},
    routes=sequence(_ROUTE, 32),
    zoom={"type": "boolean"},
    playing={"type": "boolean"},
)
_CURSOR = record(
    ("clock", "edge", "capacity", "delay", "mass", "edges", "cases"),
    clock=_NUMBER,
    edge=text(24),
    capacity=_NUMBER,
    delay=_NUMBER,
    mass=_NUMBER,
    edges={"type": "integer"},
    cases=sequence(_CASE, 4),
    focus=_FOCUS,
)
_FIELDS = (
    "schema",
    "project",
    "revision",
    "research",
    "checks",
    "understanding",
    "objections",
    "timed_credit",
    "visibility",
    "series",
)
_SCHEMA = record(
    _FIELDS,
    schema={"type": "string", "enum": ["synth.econ.status.v1"]},
    project=text(64),
    revision={"type": "integer", "minimum": 0},
    research={
        "type": "string",
        "enum": ["open", "partial", "proof", "disproof", "failed"],
    },
    checks=record(_GATES, **dict.fromkeys(_GATES, _STATUS)),
    understanding=text(16),
    objections={"type": "integer", "minimum": 0},
    timed_credit=text(16),
    visibility=text(16),
    series=sequence(_SERIES, 4),
    cursor=_CURSOR,
    figure=sequence(text(96), 5),
)
_LABELS = {
    "statement": "Statement",
    "compile": "Compilation",
    "replay": "Approved-target replay",
    "economic": "Economic model audit",
    "mathematical": "Mathematical audit",
    "didactic": "Didactic review",
    "publication": "Human publication approval",
}


def _table(label: str, rows: tuple[tuple[str, str], ...]) -> Table:
    return Table((label, "Status"), tuple(TableRow(row) for row in rows))


def present(view, fact, frame, _selected):
    data = frame or fact
    if not data:
        return _table("Synth Econ", (("Source", "Awaiting snapshot"),))
    checks = data["checks"]
    if view == "econ-arrivals":
        return Scatter(
            data["figure"][1]
            if len(data.get("figure", ())) == 5
            else "Cumulative arrivals · clock time × mass",
            tuple(
                Point(point["x"], point["y"])
                for series in data["series"]
                for point in series["points"]
            ),
        )
    if view == "econ-proof-review":
        return _table("Proof & Review", tuple((_LABELS[key], checks[key]) for key in _GATES[:5]))
    if view == "econ-learn-publish":
        return _table(
            "Learn & Publish",
            (
                ("Understanding", data["understanding"]),
                ("Reader objections", str(data["objections"])),
                (_LABELS["didactic"], checks["didactic"]),
                ("Timed benchmark credit", data["timed_credit"]),
                (_LABELS["publication"], checks["publication"]),
                ("Visibility", said_words(data["visibility"])),
            ),
        )
    if view == "econ-research":
        return _table(
            "Research",
            (
                ("Project", data["project"]),
                ("Research verdict", data["research"]),
                ("Revision", str(data["revision"])),
            )
            + tuple(
                (series["label"] + " completion", str(series["points"][-1]["x"]))
                for series in data["series"]
                if series["points"] and not data.get("figure")
            ),
        )
    raise ValueError(f"Unknown Econ view {view}")


# These panels share the host's chrome, evidence binding and trust indicator.
# The document has no buttons, script or URLs. It consumes only displayed fields.
_PANEL_STYLE = """
html,body{margin:0;padding:0;background:white;color:#181a18}
main{font:14px/1.38 "Helvetica Neue",-apple-system,sans-serif;padding:clamp(15px,5vw,28px);
max-width:660px;margin:auto;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
header{display:flex;align-items:baseline;justify-content:space-between;gap:14px}
header{font-size:13px;color:#626660;margin-bottom:15px}
header span:last-child{white-space:nowrap}
h2{font-size:clamp(20px,5vw,27px);font-weight:500;line-height:1.18;letter-spacing:-.035em;
margin:0 0 15px;text-wrap:pretty}
dl{margin:0;display:grid;grid-template-columns:minmax(0,1fr) minmax(0,auto)}
dt,dd{margin:0;padding:8px 0;border-top:1px solid #e5e7e3}
dt{padding-right:12px;color:#595e59}
dd{font-weight:500;text-align:right}
dd:not(:has(code))::first-letter{text-transform:uppercase}
.accepted{color:#126653}.rejected{color:#a03a28}.stale{color:#885820}
.pending{color:#686d68;font-weight:400}
@media(max-height:370px){main{padding:13px 19px}header{margin-bottom:9px}
h2{font-size:19px;margin-bottom:12px}dt,dd{padding:6px 0}}
@media(max-width:360px){main{font-size:13px}header{margin-bottom:14px}}
"""


def panel_markup(payload: Mapping[str, object], *, target: str | None = None) -> str:
    """Present a redacted Econ snapshot as a script-free Glyph document."""
    view = payload["view"]
    if view == "research":
        title = "Research verdict"
        entries = (
            ("Verdict", "research_verdict"),
            ("Artifacts", "artifact_count"),
            ("Checkpoints", "checkpoint_count"),
            ("Open objections", "open_objections"),
        )
    elif view == "proof_review":
        entries = (
            ("Statement", "statement"),
            ("Compilation", "compile"),
            ("Target replay", "replay"),
            ("Economic audit", "economic_audit"),
            ("Mathematical audit", "math_audit"),
        )
        passed = sum(payload[key] == "accepted" for _, key in entries)
        title = f"{passed} of {len(entries)} checks accepted"
    elif view == "learn_publish":
        title = "Ready for publication" if payload["publication_ready"] else "Review record"
        entries = (
            ("Understanding", "understanding"),
            ("Didactic review", "didactic_review"),
            ("Open objections", "open_objections"),
            ("Benchmark credit", "timed_credit"),
            ("Publication approval", "publication_gate"),
            ("Visibility", "visibility_policy"),
        )
    else:
        raise ValueError("Unknown Econ panel")

    project = escape(str(payload["project"]))
    edition = escape(str(payload["revision"]))
    content = [
        "<style>" + " ".join(_PANEL_STYLE.split()) + "</style><main>",
        f"<header><span>{project}</span><span>Revision {edition}</span></header>",
        f"<h2>{escape(title)}</h2><dl>",
    ]
    for label, key in entries:
        value = str(payload[key]).replace("_", " ")
        tone = value if value in ("accepted", "rejected", "pending", "stale") else ""
        content.append(f'<dt>{label}</dt><dd class="{tone}">{escape(value)}</dd>')
    if view == "proof_review":
        digest = f"<code>{escape(target)}</code>" if target else "Unbound"
        content.append(f"<dt>Target</dt><dd>{digest}</dd>")
    content.append("</dl></main>")
    return "".join(content)


def _strip(ctx, label, history, ceiling, width):
    """Peak-preserving bins on the same mass scale for each rate."""
    count = min(width, len(history))
    if count <= 0:
        return ""
    size = len(history)
    peaks = tuple(max(history[i * size // count : (i + 1) * size // count]) for i in range(count))
    # Glyph auto-scales each Series. Anchor both ends, then omit the anchors.
    plot = Series(label, peaks + (0, ceiling or 1))
    line = next(render_content(plot, replace(ctx, rows=1, columns=len(plot.values))))
    return line.text[:-2]


def _rows(data, view, ctx):
    width = ctx.columns

    def pair(label, value, style=Style.NORMAL):
        value = str(value)[: max(1, width - 2)]
        left = label[: max(0, width - len(value) - 1)].ljust(max(0, width - len(value)))
        return CellLine.compose(StyledLine(left, Style.MUTED), StyledLine(value, style))

    cursor = data.get("cursor")
    series = [row for row in data["series"] if row["points"]]
    if view == "econ-arrivals":
        if data.get("figure") and series:
            from .figures import figure_lines

            yield from figure_lines(data, ctx)
            return
        if not cursor or len(cursor["cases"]) != len(series):
            if not series:
                yield StyledLine("No queue witness"[:width], Style.MUTED)
            for row in series:
                yield pair(row["label"], f"{row['points'][-1]['x']:g}")
            return
        if cursor.get("focus") and ctx.columns >= 68 and ctx.rows >= 18 and series:
            from .glyph_queue import queue_lines

            yield from queue_lines(data, ctx)
            return
        yield pair(f"Queue · {cursor['edge']}", f"t {cursor['clock']:.3f}", Style.HEADING)
        cases = cursor["cases"]
        ceiling = max((max(c["history"], default=0) for c in cases), default=0)
        if ctx.rows < 2 + 2 * len(cases):
            for row, case in zip(series, cases, strict=True):
                label = row["label"]
                wait = f"wait {case['wait']:.3f}"
                strip = _strip(
                    ctx, label, case["history"], ceiling, width - len(label) - len(wait) - 2
                )
                yield pair(
                    f"{label} {strip}", wait, Style.WARNING if case["queued"] else Style.ADDED
                )
            yield pair("Arrived", " / ".join(f"{c['arrived']:.3f}" for c in cases))
            return
        yield pair("Capacity / transit", f"{cursor['capacity']:g} / {cursor['delay']:g}")
        for row, case in zip(series, cases, strict=True):
            yield pair(
                row["label"],
                f"{case['queued']:.3f} queued",
                Style.WARNING if case["queued"] else Style.ADDED,
            )
            if ctx.rows >= 2 + 3 * len(cases) and width >= 12 and case["history"]:
                yield StyledLine(
                    _strip(ctx, row["label"], case["history"], ceiling, width), Style.HEADING
                )
            yield pair(f"{case['arrived']:.3f} in", f"wait {case['wait']:.3f}")
        return
    title = {
        "econ-research": "Research",
        "econ-proof-review": "Proof & Review",
        "econ-learn-publish": "Learn & Publish",
    }[view]
    yield pair(title, data["project"], Style.HEADING)
    if ctx.rows <= 4 and view == "econ-proof-review":
        checks = data["checks"]
        yield pair("Statement / compile", f"{checks['statement']} / {checks['compile']}")
        yield pair(
            "Target replay",
            checks["replay"],
            Style.ADDED if checks["replay"] == "accepted" else Style.WARNING,
        )
        yield pair("Econ / math", f"{checks['economic']} / {checks['mathematical']}")
        return
    if ctx.rows <= 4 and view == "econ-learn-publish":
        yield pair("Reader / objections", f"{data['understanding']} / {data['objections']}")
        yield pair("Timed credit", data["timed_credit"])
        yield pair("Publication", f"{said_words(data['checks']['publication'])} · {said_words(data['visibility'])}")
        return
    if view == "econ-research" and cursor:
        if ctx.rows > 4:
            yield pair(f"{cursor['edges']} edges", f"Mass {cursor['mass']:g}")
        for row in series:
            yield pair(row["label"], f"finish {row['points'][-1]['x']:g}")
        if len(series) == 2:
            delta = series[1]["points"][-1]["x"] - series[0]["points"][-1]["x"]
            yield pair("Finish Δ", f"{delta:+.6g}", Style.WARNING if delta > 0 else Style.ADDED)
        yield pair("Verdict", data["research"])
        yield pair("Revision", data["revision"])
        return
    table = present(view, {}, data, None)
    for row in table.rows:
        label, value = row.values
        label = {
            "Approved-target replay": "Target replay",
            "Economic model audit": "Economic audit",
            "Mathematical audit": "Math audit",
            "Human publication approval": "Publication",
            "Timed benchmark credit": "Timed credit",
        }.get(label, label)
        style = {
            "accepted": Style.ADDED,
            "stale": Style.WARNING,
            "rejected": Style.ERROR,
            "pending": Style.MUTED,
        }.get(value, Style.NORMAL)
        yield pair(label, value, style)


def responsive(view, fact, frame, ctx):
    data = frame or fact
    if not data:
        return (StyledLine("Awaiting snapshot"[: ctx.columns], Style.MUTED),)
    return tuple(islice(_rows(data, view, ctx), ctx.rows))


def follow(source, endpoint):
    scheme = urlsplit(endpoint or "")
    if scheme.scheme not in {"", "file"} or scheme.netloc:
        raise ValueError("Econ source requires a local dashboard snapshot")
    path = Path(unquote(scheme.path))
    if not path.is_file() or path.is_symlink():
        raise ValueError("Econ source requires a regular dashboard snapshot file")
    previous = None
    while True:
        with path.open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            raise ValueError("Econ snapshot exceeds 16 KiB")
        if raw != previous:
            payload = json.loads(raw)
            source.health(Health.CONNECTED)
            source.update(payload)
            previous = raw
        time.sleep(1)


def _wire_schema(schema):
    """Translate constraints the native registration vocabulary does not express."""
    result = {key: value for key, value in schema.items() if key not in {"enum", "minimum"}}
    if "properties" in result:
        result["properties"] = {
            key: _wire_schema(child) for key, child in result["properties"].items()
        }
    if "items" in result:
        result["items"] = _wire_schema(result["items"])
    return result


def __getattr__(name: str):
    if name == "PACK":
        from . import PACK

        return PACK
    raise AttributeError(name)
